"""Ask the RM something in the middle of a turn and wait for the answer.

One entry point, used by every part of the turn that needs a decision only the RM can make:

    answer = await ask(HitlRequest(question="Which period?", options=[...], default_value="Q4 2024"))

What it takes care of, so no caller has to:
- how long to wait (longer when the RM has to type than when they only have to pick)
- turning the request into the JSON Schema Unique renders the card from
- holding a progress step open, which is what makes the card visible at all (Unique ticket UN-19815)
- the RM pressing Stop while the card is up
- falling back to the question's default, and saying so in the chat
- keeping the wait out of the turn's and the node's time limits, and off the latency figures

It never raises except when the RM stops the turn, and it never blocks a turn that has no chat to ask in:
every giving-up path returns a HitlAnswer whose source says what happened.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from app.constants import (
    HITL_ENABLED,
    HITL_FIELD_ANSWER,
    HITL_FIELD_CHOICE,
    HITL_FIELD_NOTES,
    HITL_MAX_ROUNDS_PER_TURN,
    HITL_MAX_TOTAL_WAIT_SECONDS,
    HITL_OPTIONS_TIMEOUT_SECONDS,
    HITL_POLL_INTERVAL_SECONDS,
    HITL_SOURCE_DECLINED,
    HITL_SOURCE_DEFAULT,
    HITL_SOURCE_NONE,
    HITL_SOURCE_RM,
    HITL_STEP_KEY,
    HITL_STEP_TEXT,
    HITL_TEXT_TIMEOUT_SECONDS,
    HITL_TOOL_NAME,
)
from app.observability import Attr, SpanName, record_output, set_current_attributes, start_span
from app.schemas.hitl import HitlAnswer, HitlRequest
from app.services import unique_elicitation
from app.services.unique_cancellation import current_cancellation, raise_if_cancelled
from app.services.unique_chat import (
    UniqueChatContext,
    current_chat_context,
    current_step_logger,
)
from app.utils.logger import logger, preview
from app.utils.timeouts import excused_wait


@dataclass
class HitlBudget:
    """What one turn has spent on asking. Held so a turn cannot be kept open by question after question."""

    rounds: int = 0
    waited_seconds: float = 0.0

    @property
    def spent(self) -> bool:
        return self.rounds >= HITL_MAX_ROUNDS_PER_TURN or self.waited_seconds >= HITL_MAX_TOTAL_WAIT_SECONDS

    def record(self, seconds: float) -> None:
        self.rounds += 1
        self.waited_seconds += seconds


# Set once per turn by the webhook (and by crash recovery), then only mutated — the same reason
# app/graph/salvage.py holds its snapshot this way: a node running in a copied context still updates the
# original. A turn with no holder is not budgeted, which is what the HTTP entrypoints want.
current_hitl_budget: ContextVar[HitlBudget | None] = ContextVar("current_hitl_budget", default=None)


def timeout_for(request: HitlRequest) -> float:
    """How long to wait: longer whenever the RM may have to type, shorter when they only pick an option."""
    return HITL_TEXT_TIMEOUT_SECONDS if request.wants_text else HITL_OPTIONS_TIMEOUT_SECONDS


def build_schema(request: HitlRequest) -> dict[str, Any]:
    """The JSON Schema Unique builds the card from: a selector for the choices, a box for free text.

    With no options at all this is the fallback template every unstructured question gets: one text box.
    """
    properties: dict[str, Any] = {}
    required: list[str] = []

    if request.options:
        properties[HITL_FIELD_CHOICE] = {
            "type": "string",
            "title": "Select one",
            "enum": [option.label for option in request.options],
        }
        required.append(HITL_FIELD_CHOICE)
        if request.allow_text:
            properties[HITL_FIELD_NOTES] = {
                "type": "string",
                "title": request.text_label,
                "multiline": True,
                "default": "",
            }
    else:
        properties[HITL_FIELD_ANSWER] = {"type": "string", "title": "Your answer", "multiline": True}
        required.append(HITL_FIELD_ANSWER)

    return {"type": "object", "properties": properties, "required": required}


def _from_content(request: HitlRequest, content: dict[str, Any], waited_ms: int) -> HitlAnswer:
    """Turn what the RM submitted back into the values the caller gave us."""
    labels = {option.label: option.value for option in request.options}
    picked = str(content.get(HITL_FIELD_CHOICE) or "")
    text = str(content.get(HITL_FIELD_NOTES) or content.get(HITL_FIELD_ANSWER) or "")
    return HitlAnswer(
        question=request.question,
        choice=labels.get(picked, picked),
        text=text.strip(),
        source=HITL_SOURCE_RM,
        waited_ms=waited_ms,
    )


def _gave_up(request: HitlRequest, source: str) -> HitlAnswer:
    """No answer. The question's default is used when it has one; otherwise the caller decides what to do."""
    if request.has_default:
        return HitlAnswer(
            question=request.question,
            choice=request.default_label or request.default_value,
            source=HITL_SOURCE_DEFAULT,
        )
    return HitlAnswer(question=request.question, source=source)


async def ask(request: HitlRequest) -> HitlAnswer:
    """Put the question to the RM and wait. See the module docstring for everything this handles."""
    ctx = current_chat_context.get()
    budget = current_hitl_budget.get()

    if not HITL_ENABLED or ctx is None or not ctx.chat_id:
        # Not asking is a decision the caller cannot see, and it changes the answer: say which of the three
        # reasons it was, and what the turn goes on with instead.
        reason = "hitl_disabled" if not HITL_ENABLED else "no_chat_context" if ctx is None else "no_chat_id"
        logger.info(
            "[HITL] not_asked reason=%s has_default=%s question=%s; the turn goes on without asking",
            reason, request.has_default, preview(request.question),
        )
        return _gave_up(request, HITL_SOURCE_NONE)
    if budget is not None and budget.spent:
        logger.info("[HITL] budget_spent rounds=%s waited_s=%.0f; not asking again this turn",
                    budget.rounds, budget.waited_seconds)
        return _gave_up(request, HITL_SOURCE_NONE)

    timeout = timeout_for(request)
    steps = current_step_logger.get()
    step_key = f"{HITL_STEP_KEY}:{(budget.rounds if budget else 0) + 1}"
    started = time.perf_counter()
    logger.info(
        "[HITL] asking round=%s chat_id=%s timeout_s=%.0f options=%s allow_text=%s default=%s step=%s question=%s",
        (budget.rounds if budget else 0) + 1, ctx.chat_id, timeout, len(request.options), request.allow_text,
        preview(request.default_label or request.default_value) if request.has_default else "-", step_key,
        preview(request.question),
    )

    # The card only renders while the assistant message has a step running, so this is not decoration.
    if steps is not None:
        await steps.start(step_key, HITL_STEP_TEXT)
    try:
        # The RM's thinking time is not the turn's work, and the room for it is made before the wait rather
        # than credited after it: a node whose own limit is shorter than the question's would otherwise expire
        # mid-wait, cancelling the question and leaving no deadline left to move. Whatever the RM does not use
        # is handed back as the block exits, so the limits stay as tight as ever on the work itself.
        with excused_wait(timeout):
            # Its own span (step.hitl): the question and options exactly as the RM saw them, and what came back.
            with start_span(SpanName.step(HITL_STEP_KEY), input_value=request.model_dump()) as span:
                answer = await _run(ctx, request, timeout=timeout)
                record_output(span, answer.model_dump())
    finally:
        waited = time.perf_counter() - started
        if budget is not None:
            budget.record(waited)
        set_current_attributes({Attr.HITL_WAIT_MS: round(waited * 1000)})

    answer = answer.model_copy(update={"waited_ms": round(waited * 1000)})
    set_current_attributes({Attr.HITL_SOURCE: answer.source})
    logger.info("[HITL] answered source=%s waited_s=%.0f choice=%s text=%s question=%s",
                answer.source, (answer.waited_ms / 1000), preview(answer.choice), preview(answer.text),
                preview(request.question))
    if steps is not None:
        await steps.finish(step_key, text=answer.describe())
    # Checked after the step is closed so a stopped turn does not leave the card's step spinning.
    await raise_if_cancelled(HITL_STEP_KEY)
    return answer


async def _run(ctx: UniqueChatContext, request: HitlRequest, *, timeout: float) -> HitlAnswer:
    """Raise the card and resolve what came back. Separate so the caller's bookkeeping always runs."""
    elicitation_id = await unique_elicitation.create(
        ctx,
        message=request.question,
        schema=build_schema(request),
        tool_name=HITL_TOOL_NAME,
        expires_in_seconds=timeout,
    )
    if elicitation_id is None:
        return _gave_up(request, HITL_SOURCE_NONE)

    watcher = current_cancellation.get()
    result = await unique_elicitation.wait(
        ctx,
        elicitation_id,
        timeout=timeout,
        poll_interval=HITL_POLL_INTERVAL_SECONDS,
        should_stop=watcher.is_cancelled if watcher is not None else None,
    )

    if result.answered:
        return _from_content(request, result.content, waited_ms=0)
    if result.refused:
        # Dismissing the card is a decision: do not then assume the default on the RM's behalf.
        return HitlAnswer(question=request.question, source=HITL_SOURCE_DECLINED)
    # Still pending (the wait ran out) or expired: the card stays the RM's to answer, but this turn moves on.
    return _gave_up(request, HITL_SOURCE_NONE)
