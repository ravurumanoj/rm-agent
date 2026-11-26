"""The chat's Stop button: whether the RM stopped the reply this turn is writing.

Unique sends no event when the RM presses Stop: it sets userAbortedAt on the assistant message. The graph asks
before every node (raise_if_cancelled in app/graph/nodes/common.py), so a stopped turn ends at the next node.

Usage:
    token = current_cancellation.set(CancellationWatcher(ctx))   # once per turn
    await raise_if_cancelled("final_agent")                      # raises TurnCancelledError after a Stop

Never fails a turn: a check that cannot reach Unique counts as "not stopped" and the turn carries on.
"""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from typing import Any

from app.services.unique_chat import UniqueChatContext
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.logger import logger

ABORT_FIELD = "userAbortedAt"  # set by Unique on the assistant message when the RM presses Stop
_CHECK_TIMEOUT_SECONDS = 5.0  # one check must never hold a node up for long
_REUSE_SECONDS = 1.0  # nodes that start together (the agents of one stage) share one check


class TurnCancelledError(Exception):
    """The RM pressed Stop: raised before the next node starts, so the turn ends there."""

    def __init__(self, node: str) -> None:
        super().__init__(f"stopped by the RM before node {node}")
        self.node = node


def _get(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)


class CancellationWatcher:
    """Reads the Stop flag of one turn's assistant message. Once stopped, it stays stopped for the turn."""

    def __init__(self, ctx: UniqueChatContext) -> None:
        self._ctx = ctx
        self._cancelled = False
        self._checked_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def enabled(self) -> bool:
        """Only a reply written into Unique's placeholder message can be stopped from the chat."""
        return bool(self._ctx.message_id)

    async def is_cancelled(self) -> bool:
        if self._cancelled or not self.enabled:
            return self._cancelled
        async with self._lock:  # parallel nodes wait for one check instead of each sending their own
            recent = self._checked_at is not None and time.monotonic() - self._checked_at < _REUSE_SECONDS
            if not (self._cancelled or recent):
                self._cancelled = await self._read_flag()
                self._checked_at = time.monotonic()
        return self._cancelled

    async def _read_flag(self) -> bool:
        try:
            message = await asyncio.wait_for(
                configure_unique_sdk().Message.retrieve_async(
                    **self._ctx.identity, id=self._ctx.message_id, chatId=self._ctx.chat_id
                ),
                _CHECK_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "[UNIQUE] stop_check_failed chat_id=%s message_id=%s error=%s: %s; carrying on as not stopped",
                self._ctx.chat_id, self._ctx.message_id, type(exc).__name__, exc,
            )
            return False
        aborted_at = _get(message, ABORT_FIELD)
        if aborted_at:
            logger.info(
                "[UNIQUE] stop_detected chat_id=%s message_id=%s %s=%s",
                self._ctx.chat_id, self._ctx.message_id, ABORT_FIELD, aborted_at,
            )
        return bool(aborted_at)


# Set per turn by the webhook; graph nodes read it before they start.
current_cancellation: ContextVar[CancellationWatcher | None] = ContextVar("current_cancellation", default=None)


async def raise_if_cancelled(node: str) -> None:
    """End the turn with TurnCancelledError when the RM has pressed Stop; a no-op when no watcher is set."""
    watcher = current_cancellation.get()
    if watcher is not None and await watcher.is_cancelled():
        raise TurnCancelledError(node)
