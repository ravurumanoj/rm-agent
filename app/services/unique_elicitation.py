"""Unique's Elicitation API: put an interactive form card in the chat and wait for the RM to fill it in.

This is the transport only — it knows nothing about agents, the graph or what the question is for. Give it a
chat context and a JSON Schema, get back what the RM did.

Usage:
    elicitation_id = await create(ctx, message="Which period?", schema=..., tool_name="rm_agent",
                                  expires_in_seconds=120)
    result = await wait(ctx, elicitation_id, timeout=120, poll_interval=2.0, should_stop=watcher.is_cancelled)
    if result.answered:
        ...  # result.content holds the fields the RM submitted

Two platform facts shape this module:
- Nothing tells us when the RM answers. Unique publishes no webhook event for a response, so the card is polled
  (their own CLI does exactly this, every 2s).
- The card only renders while the assistant message has a RUNNING step (Unique ticket UN-19815). Opening that
  step is the caller's job; see app/services/hitl.py.

Never raises on a transport problem: a card that cannot be raised or read leaves the turn free to carry on
without it.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.services.unique_chat import UniqueChatContext
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.logger import logger

# Statuses Unique reports. Anything that is not PENDING is terminal.
STATUS_PENDING = "PENDING"
# RESPONDED and COMPLETED carry responseContent; ACCEPTED is the synonym some paths produce.
ANSWERED_STATUSES = ("RESPONDED", "ACCEPTED", "COMPLETED")
REFUSED_STATUSES = ("DECLINED", "REJECTED", "CANCELLED")
STATUS_EXPIRED = "EXPIRED"

MODE_FORM = "FORM"


@dataclass(frozen=True)
class Elicitation:
    """The state of one card: where it got to, and what the RM submitted."""

    id: str
    status: str = STATUS_PENDING
    content: dict[str, Any] = field(default_factory=dict)

    @property
    def answered(self) -> bool:
        return self.status in ANSWERED_STATUSES

    @property
    def refused(self) -> bool:
        return self.status in REFUSED_STATUSES

    @property
    def pending(self) -> bool:
        """Still waiting. A local timeout while PENDING is not a refusal: the card stays live for the RM."""
        return self.status == STATUS_PENDING


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """SDK objects allow both attribute and key access; this works whichever one a build gives us."""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


async def _call(method_name: str, **params: Any) -> Any:
    """Call one Elicitation method, preferring its async form, as the MCP transport does."""
    api = getattr(configure_unique_sdk(), "Elicitation", None)
    if api is None:
        raise RuntimeError("The installed unique-sdk does not expose the Elicitation API")
    async_method = getattr(api, f"{method_name}_async", None)
    if async_method is not None:
        return await async_method(**params)
    return await asyncio.to_thread(getattr(api, method_name), **params)


async def create(
    ctx: UniqueChatContext,
    *,
    message: str,
    schema: dict[str, Any],
    tool_name: str,
    expires_in_seconds: float,
) -> str | None:
    """Raise a form card in the chat. Returns its id, or None when no card could be raised."""
    logger.debug(
        "[HITL] card_create chat_id=%s message_id=%s tool=%s fields=%s required=%s expires_in_s=%s",
        ctx.chat_id, ctx.message_id, tool_name, sorted(schema.get("properties") or {}),
        schema.get("required") or [], int(expires_in_seconds),
    )
    try:
        created = await _call(
            "create_elicitation",
            **ctx.identity,
            mode=MODE_FORM,
            message=message,
            toolName=tool_name,
            schema=schema,
            chatId=ctx.chat_id,
            messageId=ctx.message_id,
            expiresInSeconds=int(expires_in_seconds),
        )
    except Exception as exc:
        logger.warning(
            "[HITL] card_not_raised chat_id=%s error=%s: %s; the turn carries on without asking",
            ctx.chat_id, type(exc).__name__, exc,
        )
        return None
    elicitation_id = str(_get(created, "id") or "")
    if not elicitation_id:
        logger.warning("[HITL] card_without_id chat_id=%s; the turn carries on without asking", ctx.chat_id)
        return None
    logger.info("[HITL] card_raised chat_id=%s elicitation_id=%s expires_in_s=%s",
                ctx.chat_id, elicitation_id, int(expires_in_seconds))
    return elicitation_id


async def fetch(ctx: UniqueChatContext, elicitation_id: str) -> Elicitation:
    """Read one card. A read that fails counts as still pending, so a blip never ends the wait early."""
    try:
        current = await _call("get_elicitation", **ctx.identity, elicitation_id=elicitation_id)
    except Exception as exc:
        logger.warning("[HITL] card_read_failed elicitation_id=%s error=%s: %s; treated as still waiting",
                       elicitation_id, type(exc).__name__, exc)
        return Elicitation(id=elicitation_id)
    content = _get(current, "responseContent") or {}
    return Elicitation(
        id=elicitation_id,
        status=str(_get(current, "status") or STATUS_PENDING),
        content=content if isinstance(content, dict) else {},
    )


async def wait(
    ctx: UniqueChatContext,
    elicitation_id: str,
    *,
    timeout: float,
    poll_interval: float,
    should_stop: Callable[[], Awaitable[bool]] | None = None,
) -> Elicitation:
    """Poll until the RM answers, the card expires, or the local timeout runs out.

    A result that is still PENDING means the wait ran out, not that the RM said no: the card stays live and the
    caller decides what to do (a default, or carrying on without it).
    """
    deadline = time.monotonic() + timeout
    started = time.monotonic()
    polls = 0
    while True:
        current = await fetch(ctx, elicitation_id)
        polls += 1
        # Nothing reports an answer, so this loop is the only account of what the card did while the turn waited.
        logger.debug(
            "[HITL] card_poll elicitation_id=%s poll=%s status=%s waited_s=%.0f remaining_s=%.0f",
            elicitation_id, polls, current.status, time.monotonic() - started,
            max(deadline - time.monotonic(), 0.0),
        )
        if not current.pending:
            logger.info(
                "[HITL] card_resolved elicitation_id=%s status=%s polls=%s waited_s=%.0f",
                elicitation_id, current.status, polls, time.monotonic() - started,
            )
            return current
        if time.monotonic() >= deadline:
            logger.info(
                "[HITL] card_wait_expired elicitation_id=%s waited_s=%.0f polls=%s", elicitation_id, timeout, polls
            )
            return current
        if should_stop is not None and await should_stop():
            logger.info("[HITL] card_wait_stopped elicitation_id=%s; the RM pressed Stop", elicitation_id)
            return current
        await asyncio.sleep(min(poll_interval, max(deadline - time.monotonic(), 0.0)))
