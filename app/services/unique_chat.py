"""Everything the agent sends back to the Unique chat UI: reply with references, progress steps and live text."""

from __future__ import annotations

import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from app.config import settings
from app.services.citations import ReferenceManager
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.logger import logger

STEP_RUNNING = "RUNNING"
STEP_COMPLETED = "COMPLETED"
STEP_FAILED = "FAILED"
STEP_CANCELLED = "CANCELLED"  # a step the RM stopped; FAILED stays for real failures

# Gives a step that is closed early its closing text: (step key, text it showed) -> new text.
StepTextFor = Callable[[str, str], str]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class UniqueChatContext:
    """Where in Unique a reply goes: the chat, the placeholder assistant message and the acting user."""

    chat_id: str
    assistant_id: str
    message_id: str
    user_id: str = ""
    company_id: str = ""
    user_message_id: str = ""  # the RM message that triggered the turn; excluded from history
    # The RM, as Unique reports them in payload.userMetadata; blank when not sent.
    user_name: str = ""
    first_name: str = ""
    last_name: str = ""
    display_name: str = ""
    email: str = ""

    @property
    def identity(self) -> dict[str, str]:
        user_id = (self.user_id or settings.UNIQUE_USER_ID or "").strip()
        company_id = (self.company_id or settings.UNIQUE_COMPANY_ID or "").strip()
        if not user_id or not company_id:
            # "Missing required" keeps this non-retryable in app/components/resilience.py.
            raise RuntimeError(
                "Missing required Unique identity (user_id, company_id). Send userId/companyId with the "
                "event, or set UNIQUE_COMPANY_ID and UNIQUE_USER_ID."
            )
        return {"user_id": user_id, "company_id": company_id}


def render_references(text: str, citations: list[dict[str, Any]] | None) -> tuple[str, list[dict[str, Any]]]:
    """Convert [sourceN] markers to <sup>k</sup> and build the Message.Reference list from the tracked sources.

    Our own citation rendering (ReferenceManager owns the numbering and the reference cards). Used for every reply
    that was NOT streamed natively by Unique: the LLMaaS / fallback models, the replay typing effect, salvaged and
    early replies. A natively streamed answer is rendered by Unique itself from the searchContext we send
    (app/services/unique_streaming.py), so this is currently not used on that path; to make ReferenceManager the
    owner there too, deliver it with write_assistant_message instead of write_streamed_message (see deliver_reply).
    """
    if not citations:
        return text, []
    rendered, references = ReferenceManager.from_citations(citations).to_message_references(text)
    return rendered, [reference.to_unique() for reference in references]


async def write_assistant_message(
    ctx: UniqueChatContext,
    *,
    text: str,
    citations: list[dict[str, Any]] | None = None,
    started_at: str | None = None,
) -> None:
    """Write the final reply (and its references) to the assistant message."""
    text, references = render_references(text, citations)
    sdk = configure_unique_sdk()
    completed_at = now_iso()

    if ctx.message_id:
        params: dict[str, Any] = {
            "chatId": ctx.chat_id,
            "text": text,
            "stoppedStreamingAt": completed_at,
            "completedAt": completed_at,
        }
        if started_at:
            params["startedStreamingAt"] = started_at
        if references:
            params["references"] = references
        await sdk.Message.modify_async(**ctx.identity, id=ctx.message_id, **params)
        logger.info(
            "[UNIQUE] reply_written mode=modify chat_id=%s message_id=%s chars=%s references=%s",
            ctx.chat_id, ctx.message_id, len(text), len(references),
        )
        return

    # The user-message event has no placeholder message, so a new one is created; it needs the assistantId.
    if not ctx.assistant_id:
        raise RuntimeError("Cannot create an assistant message without assistantId")
    params = {"chatId": ctx.chat_id, "assistantId": ctx.assistant_id, "role": "ASSISTANT", "text": text,
              "completedAt": completed_at}
    if references:
        params["references"] = references
    created = await sdk.Message.create_async(**ctx.identity, **params)
    logger.info(
        "[UNIQUE] reply_written mode=create chat_id=%s message_id=%s chars=%s references=%s",
        ctx.chat_id, getattr(created, "id", None) or (created.get("id") if isinstance(created, dict) else "-"),
        len(text), len(references),
    )


async def stream_reply(ctx: UniqueChatContext, text: str, citations: list[dict[str, Any]] | None = None) -> None:
    """Push the reply to the UI in growing chunks. UI only: the final write is what persists it.

    A replay of an answer that is already complete (typing effect), not real streaming. It stays the delivery for
    answers Unique did not stream itself: LLMaaS / fallback models, a native stream that failed, salvaged replies.
    """
    if not (settings.UNIQUE_STREAM_REPLY and ctx.message_id):
        return
    text, _ = render_references(text, citations)
    words = re.findall(r"\S+\s*", text)
    step = max(1, settings.UNIQUE_STREAM_CHUNK_WORDS)
    pushed = 0
    try:
        sdk = configure_unique_sdk()
        for end in range(step, len(words) + step, step):
            await sdk.Message.create_event_async(
                **ctx.identity, messageId=ctx.message_id, chatId=ctx.chat_id, text="".join(words[:end])
            )
            pushed += 1
    except Exception as exc:
        logger.warning(
            "[UNIQUE] replay_stream_failed chat_id=%s message_id=%s chunks_pushed=%s error=%s: %s; the final write "
            "still delivers the full reply", ctx.chat_id, ctx.message_id, pushed, type(exc).__name__, exc,
            exc_info=True,
        )


# --- real (native) streaming ----------------------------------------------------------------------------------

NATIVE_STREAMING_SETTING = "UNIQUE_NATIVE_STREAMING"
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def native_streaming_enabled() -> bool:
    """Whether the final answer may be streamed by Unique itself. On by default.

    Read from settings when app/config.py defines the field, otherwise from a plain environment variable of the
    same name, so an environment whose config.py predates it can still switch it off (UNIQUE_NATIVE_STREAMING=false).
    """
    value = getattr(settings, NATIVE_STREAMING_SETTING, None)
    if value is None:
        return os.getenv(NATIVE_STREAMING_SETTING, "").strip().lower() not in _FALSE_VALUES
    return bool(value)


# The chat the current turn answers into. Set once per turn by the webhook and by run recovery; the final answer
# reads it to stream natively into the RM's message. None everywhere else (tests, the REST endpoint), which simply
# keeps the normal, non-streamed path.
current_chat_context: ContextVar[UniqueChatContext | None] = ContextVar("current_chat_context", default=None)


async def write_streamed_message(
    ctx: UniqueChatContext,
    *,
    text: str,
    references: list[dict[str, Any]] | None = None,
    started_at: str | None = None,
) -> None:
    """Close a message Unique has already streamed and saved: confirm its text and references, mark it completed.

    `text` and `references` are exactly what Unique returned (markers already rendered by Unique from our
    searchContext), so the RM sees no change when this lands; it only makes the saved message final and complete.
    """
    sdk = configure_unique_sdk()
    completed_at = now_iso()
    params: dict[str, Any] = {
        "chatId": ctx.chat_id,
        "text": text,
        "stoppedStreamingAt": completed_at,
        "completedAt": completed_at,
    }
    if started_at:
        params["startedStreamingAt"] = started_at
    if references:
        params["references"] = references
    await sdk.Message.modify_async(**ctx.identity, id=ctx.message_id, **params)
    logger.info(
        "[UNIQUE] reply_written mode=native_stream chat_id=%s message_id=%s chars=%s references=%s",
        ctx.chat_id, ctx.message_id, len(text), len(references or []),
    )


async def deliver_reply(
    ctx: UniqueChatContext,
    *,
    text: str,
    citations: list[dict[str, Any]] | None = None,
    native: dict[str, Any] | None = None,
    started_at: str | None = None,
    replay: bool = True,
) -> None:
    """Deliver a finished turn's reply.

    native set: Unique already streamed the answer live (real streaming) and rendered its citations from our
    searchContext, so its own text and references are confirmed as they are and there is no replay.
    Otherwise (LLMaaS / fallback models, a native stream that failed or was corrected afterwards): the existing
    path, replay typing effect (when `replay` and UNIQUE_STREAM_REPLY are on) then our own write with
    ReferenceManager rendering.
    """
    rendered = str((native or {}).get("rendered_text") or "")
    if rendered and ctx.message_id:
        try:
            await write_streamed_message(
                ctx, text=rendered, references=(native or {}).get("references") or [], started_at=started_at
            )
            return
        except Exception as exc:
            # The RM already saw the streamed answer; our own write below makes sure it is saved and completed.
            logger.warning(
                "[UNIQUE] native_stream_confirm_failed chat_id=%s message_id=%s error=%s: %s; writing the reply with "
                "our own rendering instead", ctx.chat_id, ctx.message_id, type(exc).__name__, exc, exc_info=True,
            )
            replay = False  # the text is already on screen
    if replay:
        await stream_reply(ctx, text, citations)
    await write_assistant_message(ctx, text=text, citations=citations, started_at=started_at)


class StepLogger:
    """Shows graph progress as steps in the chat (MessageLog). Never raises: a failed log must not fail the turn.

    It remembers the open steps even when no steps are shown, so a turn that ends early can say what it was doing.
    """

    def __init__(self, ctx: UniqueChatContext) -> None:
        self._ctx = ctx
        self._order = 0
        self._running: dict[str, tuple[str, str | None]] = {}  # key -> (text shown, MessageLog id or None)

    @property
    def enabled(self) -> bool:
        return settings.UNIQUE_STEPS_ENABLED and bool(self._ctx.message_id)

    def running(self) -> dict[str, str]:
        """The open steps, key -> the text they show: what the turn is doing right now."""
        return {key: text for key, (text, _) in self._running.items()}

    async def start(self, key: str, text: str) -> None:
        self._running[key] = (text, None)  # known before the call, so a turn that ends meanwhile still lists it
        self._running[key] = (text, await self._create(key, text, STEP_RUNNING))

    async def note(self, key: str, text: str, *, status: str) -> None:
        """A step shown already closed, for something that happens between nodes (e.g. the RM pressed Stop)."""
        await self._create(key, text, status)

    async def finish(
        self, key: str, *, failed: bool = False, text: str | None = None, status: str | None = None
    ) -> None:
        """Close the step; text, when given, replaces the step text with what the step did. status overrides failed."""
        _, log_id = self._running.pop(key, ("", None))
        if log_id is None:
            logger.debug("[UNIQUE] step_not_closed key=%s; it was never shown (steps off, or its create failed)", key)
            return
        params: dict[str, Any] = {"status": status or (STEP_FAILED if failed else STEP_COMPLETED)}
        if text:
            params["text"] = text
        try:
            await configure_unique_sdk().MessageLog.update_async(
                **self._ctx.identity, message_log_id=log_id, **params
            )
            logger.debug(
                "[UNIQUE] step_closed key=%s status=%s log_id=%s still_open=%s",
                key, params["status"], log_id, sorted(self._running),
            )
        except Exception:
            logger.warning("[UNIQUE] step finish failed key=%s", key, exc_info=True)

    async def fail_running(self, text_for: StepTextFor | None = None) -> None:
        """Close every open step as failed; text_for, when given, gives each step its closing text."""
        await self._close_running(STEP_FAILED, text_for)

    async def cancel_running(self, text_for: StepTextFor | None = None) -> None:
        """Close every open step as cancelled (the RM pressed Stop); text_for as in fail_running."""
        await self._close_running(STEP_CANCELLED, text_for)

    async def _close_running(self, status: str, text_for: StepTextFor | None) -> None:
        for key, text in self.running().items():
            await self.finish(key, status=status, text=text_for(key, text) if text_for else None)

    async def _create(self, key: str, text: str, status: str) -> str | None:
        """Show a new step; returns its MessageLog id, or None when steps are off or the call failed."""
        if not self.enabled:
            logger.debug(
                "[UNIQUE] step_skipped key=%s status=%s reason=%s",
                key, status, "steps_disabled" if not settings.UNIQUE_STEPS_ENABLED else "no_assistant_message",
            )
            return None
        self._order += 1
        try:
            log = await configure_unique_sdk().MessageLog.create_async(
                **self._ctx.identity, messageId=self._ctx.message_id, text=text, status=status, order=self._order
            )
            logger.debug(
                "[UNIQUE] step_shown key=%s status=%s order=%s log_id=%s", key, status, self._order, log.id
            )
            return log.id
        except Exception:
            logger.warning("[UNIQUE] step create failed key=%s status=%s", key, status, exc_info=True)
            return None


# Set per turn by the webhook; graph nodes read it to report progress.
current_step_logger: ContextVar[StepLogger | None] = ContextVar("current_step_logger", default=None)
