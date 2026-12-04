"""The progress bar of a turn, written to Unique's MessageExecution API.

Switched on with UNIQUE_PROGRESS_ENABLED. MessageExecution only accepts type DEEP_RESEARCH, so switching it on
tells Unique this message is a deep-research execution; how the UI then renders the bar is the frontend's call
and is not documented.

What that means in practice: the chat shows the steps live and reads the execution record when a message is
loaded, so whatever is left on that record is what the RM sees when they open or reload the chat. A bar left
part-way stays part-way for good. Every path that ends a turn therefore closes it - including a turn finished by
another process after a crash (ProgressReporter.adopted, app/services/recovery.py).

Never raises. Like StepLogger, every call here is cosmetic: a progress update that fails is logged once and the
turn carries on, and an SDK without these methods degrades the same way.
"""

from __future__ import annotations

import os
import time
from contextvars import ContextVar
from typing import Any

from app.config import settings
from app.constants import INTENT_DATA_REQUEST, NODE_ORCHESTRATOR
from app.graph.progress import DONE_TITLE, INITIAL_TOTAL, node_weight, turn_total
from app.services.hitl import current_hitl_budget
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

    @classmethod
    def adopted(cls, ctx: UniqueChatContext) -> "ProgressReporter":
        """A reporter for a bar some other process opened, so a resumed run can close it.

        It knows nothing of what that turn had reached, so `finish` is the only call it can make: on success it
        fills the bar, and on failure it marks the record without touching the percentage the other process
        left, which is the last honest reading anyone has (app/services/recovery.py).
        """
        reporter = cls(ctx)
        reporter._started = reporter.enabled
        return reporter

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

    async def record(self, node: str, update: dict[str, Any]) -> None:
        """Count a finished node and move the bar to where the turn now stands.

        A node finishing is the moment the percentage changes, and the node that follows is often not one that
        reports: a stage boundary has no title of its own, and a sibling agent in the same stage may still be
        running. Waiting for the next title would hold the bar still through the longest part of a turn.
        """
        try:
            if node == NODE_ORCHESTRATOR:
                self._extend_for(update)  # the decision is what reveals how long this turn really is
            self._progress.complete(node_weight(node))
        except Exception:
            logger.warning("[UNIQUE] progress record failed node=%s", node, exc_info=True)
            return
        await self.show(self._title)  # same title, new percentage; skipped when neither moved

    async def show(self, title: str) -> None:
        """Move the bar, if anything actually changed; an unchanged bar costs no request."""
        if not (self._started and title):
            return
        percent = self._progress.percent
        if percent == self._reported and title == self._title:
            return
        self._title, self._reported = title, percent
        params: dict[str, Any] = {"percentageCompleted": percent, "progressTitle": title}
        seconds = self._progress.seconds_remaining(self._worked_seconds())
        if seconds is not None:
            params["secondsRemaining"] = seconds
        await self._update(params, what="update")

    async def finish(self, *, failed: bool = False) -> None:
        """Close the bar: full on success, failed otherwise. Only the end may report 100%.

        A failed close deliberately sends no percentage. The record keeps the last one reported, which is where
        the work actually stopped; overwriting it with the weights completed so far would let a turn that never
        delivered an answer leave a near-full bar behind.

        Safe to call more than once - the second call does nothing - so any path that is not sure the bar was
        closed can just close it (app/routes/webhook.py).
        """
        if not self._started:
            return
        self._started = False
        params: dict[str, Any] = {"status": EXECUTION_FAILED if failed else EXECUTION_COMPLETED}
        if not failed:
            params.update(percentageCompleted=100, progressTitle=DONE_TITLE)
        await self._update(params, what="finish")

    def _worked_seconds(self) -> float:
        """How long this turn has actually worked: wall clock less the time it spent waiting on the RM.

        What is left has to be extrapolated from work done, and a question the RM took two minutes to answer is
        not work. Without this, every estimate after a question is inflated by however long they thought about it.
        """
        budget = current_hitl_budget.get()
        return time.perf_counter() - self._began - (budget.waited_seconds if budget else 0.0)

    def _extend_for(self, update: dict[str, Any]) -> None:
        """Size the turn from the decision the orchestrator has just taken.

        One rule covers every pass - the first decision, a re-plan, and the pass that follows an answer from the
        RM: the turn costs what it has already spent, plus this decision and the round and answer it leads to.
        The pass being recorded is not counted yet (`record` completes it after this call), which is exactly what
        `turn_total` covers. It is declared as the difference because a total only ever grows, so the bar never
        drops (app/utils/progress.py).

        A terminal turn - greeting, decline, or a question back to the RM - has no plan and leaves the
        provisional total alone. It is either about to end, where `finish` fills the bar, or about to come back
        here with a real plan once the RM has answered.
        """
        decision = update.get("decision")
        plan = getattr(decision, "plan", None)
        if decision is None or decision.intent != INTENT_DATA_REQUEST or plan is None or plan.is_empty:
            return
        self._progress.add_total(self._progress.done + turn_total(plan) - self._progress.total)

    async def _update(self, params: dict[str, Any], *, what: str) -> None:
        try:
            await configure_unique_sdk().MessageExecution.update_async(
                **self._ctx.identity, messageId=self._ctx.message_id, **params
            )
        except Exception:
            logger.warning("[UNIQUE] progress %s failed params=%s", what, params, exc_info=True)


# Set per turn by the webhook; graph nodes read it to move the bar.
current_progress: ContextVar[ProgressReporter | None] = ContextVar("current_progress", default=None)
