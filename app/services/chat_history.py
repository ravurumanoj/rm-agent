"""Conversation history for a webhook turn: a rolling summary of older turns plus the latest turns verbatim.

Two halves, so the summariser's LLM call is not on the RM's critical path:

* load_history, before the graph runs: the chat's turns are read from Unique and the stored summary from Postgres,
  in parallel, and the block is assembled from them as they are. No LLM call.
* rollup_summary, after the reply is delivered: every HISTORY_RAW_TURNS turns the summary is updated by one LLM
  call (previous summary + the turns it does not cover yet) and stored back, overwriting the row.

The block always keeps 1..HISTORY_RAW_TURNS turns verbatim and the summary covers everything before them. With
n = 3: 6 turns are the summary of 1-3 plus 4, 5 and 6 verbatim; 9 turns are the summary of 1-6 plus 7, 8 and 9;
10 turns are the summary of 1-9 plus 10; 11 turns are the summary of 1-9 plus 10 and 11.

The rollup counts the turn that has just finished, so the next turn opens with its summary already at the point
that turn's block needs. The finished turn is never in the block being folded, so the rollup needs only the turns
load_history already read.

Never raises: if Unique, Postgres or the LLM fails, a warning is logged and the turn goes on with what is left (in
the worst case an empty block, so the caller uses the in-process history). A failed rollup leaves the stored
summary behind, and the next turn folds the turns it missed, so nothing is lost.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.base import get_shared_llm
from app.components.llm_call_context import llm_call
from app.components.messages import extract_text
from app.config import settings
from app.observability import (
    SpanKind,
    SpanName,
    get_correlation_id,
    no_llm_spans,
    record_failure,
    record_output,
    set_attributes,
    start_span,
)
from app.prompts.history import HISTORY_SUMMARY_SYSTEM_TEMPLATE, HISTORY_SUMMARY_USER_TEMPLATE
from app.services.history_store import StoredSummary, get_summary, save_summary, store_enabled
from app.services.unique_chat import UniqueChatContext
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.datetime_utils import format_timestamp
from app.utils.logger import logger

_SUP_MARKER = re.compile(r"<sup>\s*\d+\s*</sup>")
_NOTHING_TO_KEEP = "NONE"  # what the summariser answers when there is nothing worth remembering

Turn = list[dict[str, str]]


@dataclass(frozen=True)
class HistoryContext:
    """What one turn needs from the chat history: the block for the prompt, and what rollup_summary needs
    afterwards to fold the turns the stored summary does not cover yet."""

    block: str = ""  # empty when the history is unavailable or the chat has no earlier turns
    turns: list[Turn] = field(default_factory=list)  # the chat's earlier turns, oldest first
    summary: str = ""  # the stored summary the block was built with ("" when it has to be rebuilt)
    covered: int = 0  # turns, from the start of the chat, that `summary` covers
    store_available: bool = False  # False when Postgres is off or unreadable: no rollup is possible


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _clean(text: str) -> str:
    """One line per message, without Unique's citation footnotes. Messages are kept whole: the size of the older
    part of the conversation is bounded by dropping turns in _fit_turns, not by truncating single messages."""
    return " ".join(_SUP_MARKER.sub("", text).split())


async def fetch_chat_messages(ctx: UniqueChatContext) -> list[dict[str, str]]:
    """Earlier USER and ASSISTANT messages of the chat, oldest first, without the current turn's messages."""
    result = await configure_unique_sdk().Message.list_async(**ctx.identity, chatId=ctx.chat_id)
    current = {ctx.message_id, ctx.user_message_id} - {""}
    messages = []
    items = _get(result, "data")
    if items is None:
        items = result if isinstance(result, list) else []
    for item in items:
        role = str(_get(item, "role") or "").upper()
        text = _clean(str(_get(item, "text") or ""))
        if role not in ("USER", "ASSISTANT") or not text or _get(item, "id") in current:
            continue
        messages.append({"role": role, "text": text, "created_at": str(_get(item, "createdAt") or "")})
    if all(message["created_at"] for message in messages):
        messages.sort(key=lambda message: message["created_at"])
    return messages


def group_turns(messages: list[dict[str, str]]) -> list[Turn]:
    """A turn is one RM message plus the replies to it."""
    turns: list[Turn] = []
    for message in messages:
        if message["role"] == "USER" or not turns:
            turns.append([message])
        else:
            turns[-1].append(message)
    return turns


def _render(turns: list[Turn]) -> list[str]:
    """One line per message, prefixed with when it was sent, so the reader can weigh how recent it is.

    Messages whose timestamp the API did not return (or that cannot be parsed) keep their plain line.
    """
    lines = []
    for turn in turns:
        for message in turn:
            speaker = "User" if message["role"] == "USER" else "Assistant"
            sent_at = format_timestamp(message.get("created_at", ""))
            lines.append(f"  [{sent_at}] {speaker}: {message['text']}" if sent_at else f"  {speaker}: {message['text']}")
    return lines


def _fit_turns(turns: list[Turn], max_chars: int) -> list[Turn]:
    """Keep the newest turns that fit in `max_chars`, dropping the oldest ones first.

    Each turn is measured and kept whole, so a question and its answer are never split. The last turn taken may
    push the total a little past the limit. A limit of 0 or less means no limit.
    """
    if max_chars <= 0:
        return turns
    kept: list[Turn] = []
    total = 0
    for turn in reversed(turns):
        if total >= max_chars:  # budget spent; the turn before this one was kept whole, even if it went over
            break
        kept.append(turn)
        total += len("\n".join(_render([turn])))
    kept.reverse()
    if len(kept) < len(turns):
        logger.info(
            "[HISTORY] turns_trimmed kept=%s dropped=%s chars=%s limit=%s",
            len(kept), len(turns) - len(kept), total, max_chars,
        )
    return kept


def summary_target(total_turns: int, every: int) -> int:
    """How many turns, from the start, the summary should cover: the largest multiple of `every` that still leaves
    at least one turn verbatim. With every 3: 3 turns -> 0; 4 -> 3; 6 -> 3; 9 -> 6; 10 -> 9; 11 -> 9.

    So the block holds 1..every turns verbatim and the summary covers everything before them."""
    return max(0, (total_turns - 1) // every) * every


async def summarize_turns(previous_summary: str, turns: list[Turn]) -> str | None:
    """Fold `turns` into `previous_summary` with one LLM call, which is not traced. "" means there is nothing worth
    keeping; None means the call failed (error, timeout or an empty reply), so the stored summary stays as it is."""
    transcript = "\n".join(_render(turns))
    try:
        # no_llm_spans: the summariser is the app's own housekeeping, so it is not traced (see rollup_summary).
        with llm_call("history_summary"), no_llm_spans():
            reply = await asyncio.wait_for(
                get_shared_llm().ainvoke(
                    [
                        SystemMessage(
                            content=HISTORY_SUMMARY_SYSTEM_TEMPLATE.format(max_words=settings.HISTORY_SUMMARY_MAX_WORDS)
                        ),
                        HumanMessage(
                            content=HISTORY_SUMMARY_USER_TEMPLATE.format(
                                previous_summary=previous_summary or "(none yet)", transcript=transcript
                            )
                        ),
                    ]
                ),
                timeout=settings.HISTORY_SUMMARY_TIMEOUT_SECONDS,
            )
    except Exception:
        logger.warning("[HISTORY] summary_failed turns=%s", len(turns), exc_info=True)
        return None
    text = extract_text(reply.content).strip()
    if not text:
        logger.warning("[HISTORY] summary_failed turns=%s reason=empty reply", len(turns))
        return None
    return "" if text.upper() == _NOTHING_TO_KEEP else text


def _failure_reason(exc: Exception) -> tuple[str, bool]:
    """(why a bounded call failed, whether it was the time limit)."""
    if isinstance(exc, TimeoutError):
        return f"timed out after {settings.HISTORY_FETCH_TIMEOUT_SECONDS:.0f}s", True
    return f"{type(exc).__name__}: {exc}", False


async def _load_turns(ctx: UniqueChatContext, span: Any) -> list[Turn] | None:
    """The chat's turns from Unique, or None (after a warning and a marked span) when they cannot be read."""
    try:
        # Bounded so a slow Unique API cannot hold the turn up.
        messages = await asyncio.wait_for(fetch_chat_messages(ctx), settings.HISTORY_FETCH_TIMEOUT_SECONDS)
    except Exception as exc:
        reason, timed_out = _failure_reason(exc)
        logger.warning(
            "[HISTORY] unique_fetch_failed chat_id=%s reason=%s; continuing without it (in-process history only)",
            ctx.chat_id, reason, exc_info=not timed_out,
        )
        record_failure(
            span, exc, where="chat history fetch from Unique failed; using the in-process history",
            kind="timeout" if timed_out else "fallback",
        )
        return None
    return group_turns(messages)


async def _load_stored(ctx: UniqueChatContext, span: Any) -> StoredSummary | None:
    """The stored summary (empty for a chat without one), or None when Postgres cannot be used. Never raises."""
    if not store_enabled():
        logger.info("[HISTORY] summary_store_disabled chat_id=%s; no stored summary is used", ctx.chat_id)
        return None
    try:
        stored = await asyncio.wait_for(
            get_summary(ctx.chat_id, ctx.assistant_id), settings.HISTORY_FETCH_TIMEOUT_SECONDS
        )
        logger.debug(
            "[HISTORY] summary_read chat_id=%s assistant_id=%s covers_turns=%s chars=%s",
            ctx.chat_id, ctx.assistant_id, stored.summarized_turns, len(stored.summary),
        )
        return stored
    except Exception as exc:
        reason, timed_out = _failure_reason(exc)
        logger.warning(
            "[HISTORY] summary_read_failed chat_id=%s reason=%s; continuing without the stored summary",
            ctx.chat_id, reason, exc_info=not timed_out,
        )
        record_failure(
            span, exc, where="stored history summary could not be read from Postgres; using recent turns only",
            kind="timeout" if timed_out else "fallback",
        )
        return None


async def _store(ctx: UniqueChatContext, summary: str, covered: int) -> None:
    """Overwrite the stored summary. A failure only costs a repeat of this work next turn, so it is just logged."""
    try:
        await asyncio.wait_for(
            save_summary(
                ctx.chat_id, ctx.assistant_id, user_id=ctx.user_id,
                user_name=ctx.display_name or ctx.user_name or ctx.email, correlation_id=get_correlation_id(),
                summary=summary, summarized_turns=covered,
            ),
            settings.HISTORY_FETCH_TIMEOUT_SECONDS,
        )
        logger.debug(
            "[HISTORY] summary_stored chat_id=%s assistant_id=%s covers_turns=%s chars=%s",
            ctx.chat_id, ctx.assistant_id, covered, len(summary),
        )
    except Exception as exc:
        reason, timed_out = _failure_reason(exc)
        logger.warning(
            "[HISTORY] summary_save_failed chat_id=%s covered=%s reason=%s; the turns it covers are shown verbatim "
            "next turn, which folds them again",
            ctx.chat_id, covered, reason, exc_info=not timed_out,
        )


async def load_history(ctx: UniqueChatContext) -> HistoryContext:
    """History for the turn: the rolling summary of older turns, then the latest turns verbatim.

    The block is built from the stored summary as it is, with no LLM call: rollup_summary brings it up to date
    after the reply is delivered. An empty block when the chat is unavailable or has no earlier turns. Traced as
    step.load_history; any fallback marks the step failed.
    """
    if not (settings.UNIQUE_HISTORY_ENABLED and ctx.chat_id):
        return HistoryContext()
    with start_span(SpanName.step("load_history"), kind=SpanKind.CHAIN) as span:
        turns, stored = await asyncio.gather(_load_turns(ctx, span), _load_stored(ctx, span))
        if not turns:  # None: Unique failed (already reported); []: a new chat
            return HistoryContext()

        total, every = len(turns), max(1, settings.HISTORY_RAW_TURNS)
        # Without a store nothing ever summarises the older turns, so they are left out of the block.
        summary, covered = "", summary_target(total, every)

        if stored is not None:
            summary, covered = stored.summary, stored.summarized_turns
            # Covering every turn is normal (the rollup folds whole blocks), so only a count the chat cannot
            # account for means the row is stale.
            if covered > total:
                logger.warning(
                    "[HISTORY] summary_stale chat_id=%s covered=%s turns=%s; rebuilding it", ctx.chat_id, covered, total
                )
                summary, covered = "", 0

        # Always at least the newest turn, even when the summary already covers it: the RM's last exchange is worth
        # repeating verbatim so a follow-up has something concrete to point at. Normally 1..every turns; when the
        # summary lags behind (a failed rollup) the turns it misses are shown verbatim too, but never more than
        # 3 x every, so repeated failures cannot grow the block without limit.
        start = min(max(covered, total - 3 * every), total - 1)  # total >= 1: an empty chat returned above
        recent = _fit_turns(turns[start:], settings.HISTORY_SUMMARY_MAX_CHARS)

        sections = []
        if summary:
            sections.append(f"Summary of earlier conversation:\n{summary}")
        sections.append("Recent conversation:\n" + "\n".join(_render(recent)))
        block = "\n\n".join(sections) + "\n\n"
        logger.info(
            "[HISTORY] built chat_id=%s turns=%s summary_covers=%s recent=%s summary_chars=%s block_chars=%s",
            ctx.chat_id, total, covered, len(recent), len(summary), len(block),
        )
        set_attributes(
            span,
            {
                "app.history.turns": total,
                "app.history.summarised_turns": covered,
                "app.history.recent_turns": len(recent),
                "app.history.summary_chars": len(summary),
                "app.history.store_available": stored is not None,
            },
        )
        record_output(span, block)
        return HistoryContext(
            block=block, turns=turns, summary=summary, covered=covered, store_available=stored is not None
        )


async def rollup_summary(ctx: UniqueChatContext, history: HistoryContext) -> None:
    """Fold the turns the stored summary does not cover yet, after the turn's reply has been delivered.

    Counts the turn that has just finished (+1), so the next turn's load_history opens with its summary already at
    the point that turn's block needs. summary_target always leaves at least one turn verbatim, so the finished
    turn is never in the slice being folded and its text is not needed here: with every 3, the end of turn 7 folds
    turns 4-6.

    Call it off the RM's critical path, once the reply is written, and outside the turn's trace: it is the app's
    own housekeeping, so it shows up in no trace and its tokens count against no turn. Never raises: a failed
    rollup leaves the stored summary where it was, and the next turn folds the turns it missed.
    """
    if not history.store_available:  # Postgres off or unreadable: there is nowhere to put the result
        return
    every = max(1, settings.HISTORY_RAW_TURNS)
    target = summary_target(len(history.turns) + 1, every)
    if target <= history.covered:  # the summary already reaches as far as it should
        return

    # Normally the latest `every` turns; after failed rollups, all the ones missed, up to the target.
    new_turns = _fit_turns(history.turns[history.covered:target], settings.HISTORY_SUMMARY_MAX_CHARS)
    updated = await summarize_turns(history.summary, new_turns)
    if updated is None:  # already logged with the reason
        logger.warning(
            "[HISTORY] summary_not_updated chat_id=%s covered=%s target=%s; it stays as it is and the turns it "
            "misses are shown verbatim next turn",
            ctx.chat_id, history.covered, target,
        )
        return
    logger.info(
        "[HISTORY] summary_rolled_up chat_id=%s covered=%s->%s folded_turns=%s summary_chars=%s",
        ctx.chat_id, history.covered, target, len(new_turns), len(updated),
    )
    await _store(ctx, updated, target)
