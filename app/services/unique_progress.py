"""The progress bar of a turn, written to Unique's MessageExecution API.

Off by default (UNIQUE_PROGRESS_ENABLED). MessageExecution only accepts type DEEP_RESEARCH, so switching it on
tells Unique this message is a deep-research execution; how the UI then renders the bar is the frontend's call
and is not documented, which is why this ships disabled and is turned on per environment once seen.

Never raises. Like StepLogger, every call here is cosmetic: a progress update that fails is logged once and the
turn carries on, and an SDK without these methods degrades the same way.
"""

from __future__ import annotations

import os
import time
from contextvars import ContextVar
from typing import Any

from app.config import settings
from app.constants import INTENT_DATA_REQUEST, NODE_ORCHESTRATOR, PHASE_REPLAN
from app.graph.progress import DONE_TITLE, INITIAL_TOTAL, node_weight, round_weight, turn_total
from app.services.unique_chat import UniqueChatContext
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.logger import logger
from app.utils.progress import WeightedProgress

EXECUTION_TYPE = "DEEP_RESEARCH"  # the only type the API accepts
EXECUTION_COMPLETED = "COMPLETED"
EXECUTION_FAILED = "FAILED"

SETTING_NAME = "UNIQUE_PROGRESS_ENABLED"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def progress_enabled() -> bool:
    """Whether the bar is switched on, from either place it can be configured.

    `UNIQUE_PROGRESS_ENABLED: bool = False` added to app/config.py picks the value up from .env the usual way;
    without that field a plain environment variable of the same name also works, so a container can enable it
    with no code change. Absent both, the bar stays off and nothing is sent.
    """
    if getattr(settings, SETTING_NAME, False):
        return True
    return os.getenv(SETTING_NAME, "").strip().lower() in _TRUE_VALUES


class ProgressReporter:
    """Turns finished graph nodes into a percentage on the assistant message."""

    def __init__(self, ctx: UniqueChatContext) -> None:
        self._ctx = ctx
        self._progress = WeightedProgress(INITIAL_TOTAL)
        self._started = False
        self._title = ""
        self._reported = -1
        self._began = time.perf_counter()

    @property
    def enabled(self) -> bool:
        return progress_enabled() and bool(self._ctx.message_id)

    async def start(self, title: str) -> None:
        """Open the bar at 0%. Not queueable: queueing would hold the turn behind other executions."""
        if not self.enabled:
            return
        try:
            await configure_unique_sdk().MessageExecution.create_async(
                **self._ctx.identity,
                messageId=self._ctx.message_id,
                type=EXECUTION_TYPE,
                isQueueable=False,
                progressTitle=title,
            )
            self._started = True
        except Exception:
            logger.warning("[UNIQUE] progress start failed; the turn continues without a progress bar", exc_info=True)

    def record(self, node: str, update: dict[str, Any]) -> None:
        """Count a finished node. No request is sent: the next node's `show` carries the new percentage."""
        try:
            if node == NODE_ORCHESTRATOR:
                self._extend_for(update)  # the decision is what reveals how long this turn really is
            self._progress.complete(node_weight(node))
        except Exception:
            logger.warning("[UNIQUE] progress record failed node=%s", node, exc_info=True)

    async def show(self, title: str) -> None:
        """Move the bar, if anything actually changed; an unchanged bar costs no request."""
        if not (self._started and title):
            return
        percent = self._progress.percent
        if percent == self._reported and title == self._title:
            return
        self._title, self._reported = title, percent
        params: dict[str, Any] = {"percentageCompleted": percent, "progressTitle": title}
        seconds = self._progress.seconds_remaining(time.perf_counter() - self._began)
        if seconds is not None:
            params["secondsRemaining"] = seconds
        await self._update(params, what="update")

    async def finish(self, *, failed: bool = False) -> None:
        """Close the bar: full on success, failed otherwise. Only the end may report 100%."""
        if not self._started:
            return
        self._started = False
        params: dict[str, Any] = {"status": EXECUTION_FAILED if failed else EXECUTION_COMPLETED}
        if not failed:
            params.update(percentageCompleted=100, progressTitle=DONE_TITLE)
        await self._update(params, what="finish")

    def _extend_for(self, update: dict[str, Any]) -> None:
        """Grow the total once the orchestrator has decided what this turn involves.

        A terminal turn (greeting, decline, a question back) needs no further work, so the starting total
        already covers it and the bar completes at once. A re-plan adds another decision and another round.
        """
        decision = update.get("decision")
        plan = getattr(decision, "plan", None)
        if decision is None or decision.intent != INTENT_DATA_REQUEST or plan is None or plan.is_empty:
            return
        if update.get("phase") == PHASE_REPLAN:
            self._progress.add_total(node_weight(NODE_ORCHESTRATOR) + round_weight(plan))
        else:
            self._progress.add_total(turn_total(plan) - INITIAL_TOTAL)

    async def _update(self, params: dict[str, Any], *, what: str) -> None:
        try:
            await configure_unique_sdk().MessageExecution.update_async(
                **self._ctx.identity, messageId=self._ctx.message_id, **params
            )
        except Exception:
            logger.warning("[UNIQUE] progress %s failed params=%s", what, params, exc_info=True)


# Set per turn by the webhook; graph nodes read it to move the bar.
current_progress: ContextVar[ProgressReporter | None] = ContextVar("current_progress", default=None)
