import asyncio
import time
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from httpcore import request
from starlette.background import BackgroundTask

from app.config import settings
from app.constants import (
    CORRELATION_ID_HEADER,
    ENTRYPOINT_WEBHOOK,
    FALLBACK_TURN_CANCELLED,
    FALLBACK_TURN_FAILURE,
    NODE_FINAL_AGENT,
    TURN_SALVAGE_RESERVE_SECONDS,
    TURN_TIMEOUT_SALVAGE_ENABLED,
)
from app.schemas.agent import WebhookEvent
from app.services.chat_history import load_history, rollup_summary
from app.services.citations import readable_answer
from app.observability import Attr, query_context, record_failure, record_output, set_attributes, start_trace
from app.services.hitl import HitlBudget, current_hitl_budget
from app.utils.timeouts import current_turn_limit
from app.services.unique_cancellation import CancellationWatcher, TurnCancelledError, current_cancellation
from app.services.unique_chat import (
    STEP_CANCELLED,
    STEP_COMPLETED,
    StepLogger,
    UniqueChatContext,
    current_chat_context,
    current_step_logger,
    now_iso,
    stream_reply,
    write_assistant_message,
    write_streamed_message,
)
from app.services.unique_progress import ProgressReporter, current_progress
from app.services.unique_webhook import is_duplicate_event, verify_webhook_signature
from app.graph.nodes.common import NodeTimeoutError
from app.graph.runner import run_turn
from app.graph.salvage import TurnSnapshot, current_snapshot, salvage_answer
from app.graph.step_text import (
    STEP_REASON_CANCELLED,
    STEP_REASON_FAILED,
    STEP_REASON_TIMED_OUT,
    STEP_STOPPED_TEXT,
    STEP_TIMEOUT_PARTIAL_TEXT,
    failed_step_text,
    timeout_reply,
    unfinished_work,
)
from app.services.llm_router import use_primary_model
from app.services.llm_unique import use_unique_identity
from app.tools.mcp.catalog import catalog_summary, tag_tools
from app.utils.logger import logger, preview

router = APIRouter(tags=["Agent"])

# Shown on the progress bar until the first node reports; the history load happens under it.
PROGRESS_START_TITLE = "Getting started"


_ANSWERABLE_EVENTS = frozenset(
    {
        "unique.chat.external-module.chosen",
        "unique.chat.user-message.created",
    }
)


# Shape of the event Unique sends (all values below are dummy). Mandatory: event, payload.chatId and
# payload.userMessage.text; everything else is optional. userId/companyId fall back to UNIQUE_USER_ID/
# UNIQUE_COMPANY_ID, and the reply goes into assistantMessage.id when given, else a new message for assistantId.
_WEBHOOK_EXAMPLE: dict[str, Any] = {
    "id": "evt_dummy_0001",
    "version": "1.0.0",
    "createdAt": 1700000000,
    "event": "unique.chat.external-module.chosen",
    "userId": "user_dummy_123",
    "companyId": "company_dummy_456",
    "payload": {
        "name": "RM Agent Module",
        "moduleId": "RM Agent Module",
        "description": "",
        "configuration": {},
        "chatId": "chat_dummy_123",
        "assistantId": "assistant_dummy_123",
        "modelChoice": "dummy-model-name",
        "userMessage": {
            "id": "msg_dummy_user_1",
            "text": "How is my portfolio performing this quarter?",
            "originalText": "How is my portfolio performing this quarter?",
            "createdAt": "2025-01-01T09:00:00.000Z",
            "language": "English",
        },
        "assistantMessage": {"id": "msg_dummy_assistant_1", "createdAt": "2025-01-01T09:00:00.020Z"},
        "assistant": {"name": "RM-Agent-Space"},
        "toolParameters": {"language": "English"},
        "userMetadata": {
            "userName": "jdoe01",
            "firstName": "Jane",
            "lastName": "DOE",
            "displayName": "Jane DOE",
            "email": "jane.doe@example.com",
            "timeZone": "Europe/London",
        },
        "toolChoices": [],
        "skillChoices": [],
        "availableSkills": [],
        "disabledTools": ["code_interpreter"],
        "mcpServers": [],
        "additionalParameters": {"userSpaceInstructions": "", "uploadedFiles": [], "selectedUploadedFiles": []},
    },
}

# Swagger schema: only the mandatory keys are marked required; the rest are documented as optional.
_WEBHOOK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["event", "payload"],
    "properties": {
        "id": {"type": "string", "description": "Optional. Event id; a repeated id is ignored as a duplicate."},
        "version": {"type": "string", "description": "Optional."},
        "createdAt": {"type": "integer", "description": "Optional. Unix timestamp of the event."},
        "event": {
            "type": "string",
            "description": "Mandatory. unique.chat.external-module.chosen or unique.chat.user-message.created.",
        },
        "userId": {"type": "string", "description": "Optional. Falls back to UNIQUE_USER_ID."},
        "companyId": {"type": "string", "description": "Optional. Falls back to UNIQUE_COMPANY_ID."},
        "payload": {
            "type": "object",
            "required": ["chatId", "userMessage"],
            "properties": {
                "chatId": {"type": "string", "description": "Mandatory. Chat the reply is written to."},
                "modelChoice": {
                    "description": "Optional. Model for this turn: a model name, or an object with a name key.",
                    "oneOf": [{"type": "string"}, {"type": "object"}],
                },
                "userMessage": {
                    "type": "object",
                    "required": ["text"],
                    "properties": {
                        "text": {"type": "string", "description": "Mandatory. The RM's question."},
                        "id": {"type": "string", "description": "Optional. Excluded from the chat history."},
                    },
                },
                "assistantMessage": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Optional. Reply goes here; else a new message."},
                    },
                },
                "assistantId": {"type": "string", "description": "Optional. Needed when assistantMessage.id is empty."},
                "userMetadata": {
                    "type": "object",
                    "description": "Optional. The RM: userName, firstName, lastName, displayName, email, timeZone.",
                },
                "configuration": {"type": "object", "description": "Optional."},
                "mcpServers": {
                    "type": "array",
                    "description": (
                        "Optional. MCP servers and tools Unique resolved for the space: id, name, systemPrompt, "
                        "tools[name (<server>_<tool>), description, inputSchema, ...]. Empty: no connector resolved."
                    ),
                    "items": {"type": "object"},
                },
            },
        },
    },
}


def _response(
    correlation_id: str,
    *,
    success: bool,
    handled: bool | None = None,
    reason: str | None = None,
    status_code: int = 200,
    background: BackgroundTask | None = None,
) -> JSONResponse:
    content: dict[str, Any] = {"success": success, "correlation_id": correlation_id}
    if handled is not None:
        content["handled"] = handled
    if reason is not None:
        content["reason"] = reason
    return JSONResponse(
        status_code=status_code,
        content=content,
        headers={CORRELATION_ID_HEADER: correlation_id},
        background=background,
    )


def _ignored(correlation_id: str, event: Any, reason: str, detail: str = "", response_reason: str | None = None) -> JSONResponse:
    """A valid delivery this module does not answer: logged once with the reason, acknowledged with 200."""
    logger.info("[WEBHOOK] ignored reason=%s event=%s event_id=%s %s", reason, event.event, event.id, detail)
    return _response(correlation_id, success=True, handled=False, reason=response_reason)


def _requested_model(payload: Any) -> str:
    """Model name from the payload's modelChoice (a name or an object with "name"); empty when not sent."""
    choice = payload.modelChoice
    if isinstance(choice, dict):
        choice = choice.get("name")
    return str(choice or "").strip()


def _build_webhook_metadata(ctx: UniqueChatContext) -> dict[str, Any]:
    """Request metadata from the event. Client and portfolio ids are not sent by Unique: they come from the RM's question."""
    return {
        # Used by the admin agent to reach the CLM assistant as this user.
        "user_id": ctx.user_id,
        "company_id": ctx.company_id,
        "user_name": ctx.user_name,
        "first_name": ctx.first_name,
        "last_name": ctx.last_name,
        "display_name": ctx.display_name,
        "email": ctx.email,
    }


@router.post(
    "/relationship-manager/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": _WEBHOOK_SCHEMA,
                    "example": _WEBHOOK_EXAMPLE,
                }
            },
        }
    },
)
async def relationship_manager_webhook(request: Request) -> JSONResponse:
    """Unique-compatible webhook endpoint for external-module/user-message events.

    The HTTP delivery is not traced (logs cover it); the turn it starts is one trace of its own, see _answer_event.
    """
    correlation_id = getattr(request.state, "correlation_id", "")
    raw_body = await request.body()
    sig_header = request.headers.get("X-Unique-Signature", "")
    timestamp = request.headers.get("X-Unique-Created-At", "")

    try:
        verify_webhook_signature(raw_body, sig_header, timestamp)
    except RuntimeError as exc:
        logger.warning("[WEBHOOK] rejected status=503 reason=verification_unavailable error=%s", exc)
        return _response(correlation_id, success=False, reason="verification_unavailable", status_code=503)
    except Exception as exc:
        logger.warning("[WEBHOOK] rejected status=400 reason=invalid_signature error=%s", exc)
        return _response(correlation_id, success=False, reason="invalid_signature", status_code=400)

    try:
        event = WebhookEvent.model_validate_json(raw_body)
        sig_header = request.headers.get("X-Unique-Signature", "")
        timestamp = request.headers.get("X-Unique-Created-At", "")
        logger.info(
            "[WEBHOOK] headers signature=%s created_at=%s all=%s",
            sig_header, timestamp, {k: v for k, v in request.headers.items() if k.lower().startswith("x-unique")},
        )

        logger.info("[WEBHOOK] raw request body \n %s \n", raw_body)
    except Exception as exc:
        logger.warning("[WEBHOOK] rejected status=400 reason=invalid_body bytes=%s error=%s", len(raw_body), exc)
        return _response(correlation_id, success=False, reason="invalid_body", status_code=400)

    if event.event not in _ANSWERABLE_EVENTS:
        return _ignored(correlation_id, event, "unsupported_event")

    payload = event.payload
    user_text = payload.userMessage.text.strip()
    chat_id = payload.chatId.strip()

    if not user_text or not chat_id:
        return _ignored(
            correlation_id, event, "missing_chat_or_text", f"has_chat_id={bool(chat_id)} has_text={bool(user_text)}"
        )

    if is_duplicate_event(event.id):
        return _ignored(correlation_id, event, "duplicate_event", response_reason="duplicate_event")

    user = payload.userMetadata
    ctx = UniqueChatContext(
        chat_id=chat_id,
        assistant_id=payload.assistantId.strip(),
        message_id=payload.assistantMessage.id.strip(),
        user_id=event.userId.strip(),
        company_id=event.companyId.strip(),
        user_message_id=payload.userMessage.id.strip(),
        user_name=user.userName.strip(),
        first_name=user.firstName.strip(),
        last_name=user.lastName.strip(),
        display_name=user.displayName.strip(),
        email=user.email.strip(),
    )
    metadata = _build_webhook_metadata(ctx)
    model = _requested_model(payload)
    mcp_servers = tag_tools(payload.mcpServers, payload.configuration)

    logger.info(
        "[WEBHOOK] accepted event=%s event_id=%s chat_id=%s user_id=%s user_name=%s model=%s mcp_servers=%s "
        "user_text=%s",
        event.event, event.id, chat_id, ctx.user_id, ctx.user_name or "-", model or "-",
        catalog_summary(mcp_servers), preview(user_text),
    )
    # Answer after responding: Unique retries slow deliveries, and the turn can take far longer than its timeout.
    return _response(
        correlation_id,
        success=True,
        handled=True,
        background=BackgroundTask(
            _answer_event, ctx, user_text=user_text, metadata=metadata, event_name=event.event, model=model,
            mcp_servers=mcp_servers,
        ),
    )


async def _answer_event(
    ctx: UniqueChatContext,
    *,
    user_text: str,
    metadata: dict[str, Any],
    event_name: str,
    model: str = "",
    mcp_servers: list[dict[str, Any]] | None = None,
) -> None:
    """Run the turn and write the reply (with references) to the Unique chat.

    The turn ends early, with a reply that says why, when the RM presses Stop (checked before every node), when it
    runs past TURN_TIMEOUT_SECONDS or a node past its own limit, and when it fails.
    """
    steps = StepLogger(ctx)
    progress = ProgressReporter(ctx)
    token = current_step_logger.set(steps)
    progress_token = current_progress.set(progress)
    cancellation_token = current_cancellation.set(CancellationWatcher(ctx))
    # Where the final answer may be streamed live by Unique (real streaming); read by the final agent.
    chat_token = current_chat_context.set(ctx)
    # Holds how far the graph got, so a turn cancelled by its own limit can still be answered from what it
    # gathered. Mutated by the runner, read by _reply_timed_out (app/graph/salvage.py).
    snapshot_token = current_snapshot.set(TurnSnapshot())
    # What this turn has spent waiting on the RM: capped so questions cannot keep a turn open for ever, and
    # subtracted from the turn's latency so waiting is never counted as work (app/services/hitl.py).
    budget = HitlBudget()
    hitl_token = current_hitl_budget.set(budget)
    started_at = now_iso()
    t0 = time.perf_counter()
    # One trace per query: identity first, then the root span, a new trace  that covers the whole turn: history load, graph and reply delivery, so its latency is the turn's.
    # The payload's model (if any) is the primary for every LLM call in this turn; configured models stay as fallbacks.
    with use_primary_model(model), use_unique_identity(ctx.user_id, ctx.company_id), query_context(
        session_id=ctx.chat_id, user_id=ctx.user_id, user_name=ctx.user_name, user_email=ctx.email
    ), start_trace(
        input_value=user_text,
        attributes={"app.webhook.event": event_name, "app.llm.requested_model": model or "-"},
    ) as span:
        # fetch the chat history while the turn is being set up; it is summarised after the reply, see below.
        history_task = asyncio.create_task(load_history(ctx))
        stage = "turn"  # what failed, for the root span's error message
        await progress.start(PROGRESS_START_TITLE)  # no-op unless the progress bar is switched on
        turn_limit: asyncio.Timeout | None = None
        try:
            # The turn limit covers the work, history load included, until the answer is ready.
            async with asyncio.timeout(_graph_budget()) as turn_limit:
                # Published so a node that waits on the RM can hold the limit open for that wait (excused_wait).
                limit_token = current_turn_limit.set(turn_limit)
                try:
                    # An empty block when unavailable: run_turn then falls back to the in-process history.
                    history = await history_task
                    # resume_context is where the answer goes if this pod dies mid-turn: it is the only record
                    # of the placeholder message id, which another instance would need to deliver the reply.
                    result = await run_turn(
                        session_id=ctx.chat_id, message=user_text, metadata=metadata, history_block=history.block,
                        assistant_id=ctx.assistant_id,
                        entrypoint=ENTRYPOINT_WEBHOOK,
                        # The model travels with the context so a resumed turn answers on the model the RM picked.
                        requested_model=model,
                        resume_context={**asdict(ctx), "requested_model": model},
                        # Kept in the graph state, so every checkpoint carries them for a resumed run.
                        mcp_servers=mcp_servers or [],
                    )
                finally:
                    current_turn_limit.reset(limit_token)
            # Reply delivery has no span of its own: its time is part of the root span and shown on it.
            stage, delivery_started = "reply delivery", time.perf_counter()
            await _deliver(ctx, result, started_at=started_at)
            await progress.finish()  # the reply is delivered, so the bar is genuinely full
            set_attributes(span, {
                "app.reply.delivery_ms": round((time.perf_counter() - delivery_started) * 1000),
                "app.reply.native_stream": getattr(result, "native_reply", None) is not None,
            })
        except TurnCancelledError as exc:
            logger.info(
                "[WEBHOOK] turn_stopped chat_id=%s event=%s before_node=%s duration_ms=%s; sending the stopped reply",
                ctx.chat_id, event_name, exc.node, _elapsed_ms(t0),
            )
            set_attributes(span, {"app.webhook.success": False, "app.turn.cancelled": True})
            await steps.cancel_running(lambda key, text: failed_step_text(key, text, STEP_REASON_CANCELLED))
            await steps.note("stopped", STEP_STOPPED_TEXT, status=STEP_CANCELLED)
            await _write_early_reply(ctx, span, progress, FALLBACK_TURN_CANCELLED, started_at=started_at)
            return
        except Exception as exc:
            if _timed_out(exc, turn_limit):
                await _reply_timed_out(ctx, span, steps, progress, exc, event_name=event_name, t0=t0, started_at=started_at)
            else:
                logger.exception(
                    "[WEBHOOK] turn_failed chat_id=%s event=%s duration_ms=%s; sending the failure reply",
                    ctx.chat_id, event_name, _elapsed_ms(t0),
                )
                record_failure(span, exc, where=f"{stage} failed; the RM is sent the failure reply")
                await steps.fail_running(lambda key, text: failed_step_text(key, text, STEP_REASON_FAILED))
                await _write_early_reply(ctx, span, progress, FALLBACK_TURN_FAILURE, started_at=started_at)
            set_attributes(span, {"app.webhook.success": False})
            return
        finally:
            # Waiting on the RM is not the turn's own work, so the trace says how much of its wall clock was.
            set_attributes(span, {
                Attr.HITL_COUNT: budget.rounds,
                Attr.TURN_COMPUTE_MS: max(round((time.perf_counter() - t0 - budget.waited_seconds) * 1000), 0),
            })
            current_step_logger.reset(token)
            current_progress.reset(progress_token)
            current_cancellation.reset(cancellation_token)
            current_snapshot.reset(snapshot_token)
            current_chat_context.reset(chat_token)
            current_hitl_budget.reset(hitl_token)
            # Backstop, and a no-op on every path above, which all close the bar themselves. It is here for the
            # one that reaches none of them: the background task being cancelled outright (a shutdown, a dropped
            # connection), which is not an Exception and so is caught by nothing. A bar left open keeps its last
            # percentage on that message for good, which is what the RM would see on their next page load.
            # Last in the block so that if the close itself is cut short, nothing above it has been skipped.
            await progress.finish(failed=True)

        logger.info(
            "[WEBHOOK] handled chat_id=%s event=%s duration_ms=%s history_chars=%s reply_length=%s citations=%s reply=%s",
            ctx.chat_id, event_name, round((time.perf_counter() - t0) * 1000), len(history.block), len(result.reply),
            len(result.citations), preview(result.reply),
        )
        set_attributes(span, {"app.webhook.success": True, "app.reply_length": len(result.reply)})

    # The RM has their answer, so the summariser's LLM call costs them nothing. Deliberately placed here: outside
    # the turn limit (which this turn may have nearly spent), outside the root span (housekeeping belongs in no
    # trace of the RM's, and its tokens in no turn's totals), and past the early-exit branches, which all return -
    # a stopped, timed-out or failed turn is not worth summarising, and the next turn's rollup folds the turns this
    # one skipped. Never raises. The identity is re-bound so the call still acts as the RM in Unique; the model is
    # not, so the summariser runs on the configured chain rather than the model this turn requested.
    with use_unique_identity(ctx.user_id, ctx.company_id):
        await rollup_summary(ctx, history)


def _elapsed_ms(t0: float) -> int:
    return round((time.perf_counter() - t0) * 1000)


async def _deliver(ctx: UniqueChatContext, result: Any, *, started_at: str) -> None:
    """Deliver an answered turn's reply.

    Natively streamed (real streaming on a Unique model): Unique already showed the answer live and rendered its
    citations, so its saved text and references are confirmed as they are. Otherwise (LLMaaS / fallback models, a
    native stream that failed or was corrected): the existing replay, then our own write and citation rendering.
    """
    native = getattr(result, "native_reply", None) or {}
    if native.get("rendered_text") and ctx.message_id:
        try:
            await write_streamed_message(
                ctx, text=native["rendered_text"], references=native.get("references") or [], started_at=started_at
            )
            return
        except Exception as exc:
            # The RM already saw the streamed answer; our own write below makes sure it is saved and completed.
            logger.warning(
                "[WEBHOOK] native_stream_confirm_failed chat_id=%s message_id=%s error=%s: %s; writing the reply "
                "with our own rendering instead", ctx.chat_id, ctx.message_id, type(exc).__name__, exc, exc_info=True,
            )
            await write_assistant_message(ctx, text=result.reply, citations=result.citations, started_at=started_at)
            return
    await stream_reply(ctx, result.reply, result.citations)
    await write_assistant_message(ctx, text=result.reply, citations=result.citations, started_at=started_at)


def _graph_budget() -> float:
    """Seconds the turn's work gets before it is cut off.

    With the salvage switched on, the reserve is held back from TURN_TIMEOUT_SECONDS so that writing the partial
    answer happens inside the turn's limit rather than on top of it. The work keeps at least half the limit
    whatever the reserve is set to, so a small TURN_TIMEOUT_SECONDS can never leave the graph less time than the
    answer it is meant to produce. Switched off, the work gets the whole limit, exactly as it did before.
    """
    if not TURN_TIMEOUT_SALVAGE_ENABLED:
        return settings.TURN_TIMEOUT_SECONDS
    return max(settings.TURN_TIMEOUT_SECONDS - TURN_SALVAGE_RESERVE_SECONDS, settings.TURN_TIMEOUT_SECONDS / 2)


async def _reply_salvaged(
    ctx: UniqueChatContext, span: Any, steps: StepLogger, progress: ProgressReporter, *, started_at: str
) -> bool:
    """Answer a timed-out turn from the evidence it gathered. False when there was nothing to answer from.

    The steps that did not finish are already closed as failed by the caller, so what the RM is left with is an
    honest picture: the lookups that were cut off, then the answer built from the ones that returned.
    """
    answer = await salvage_answer(limit_seconds=TURN_SALVAGE_RESERVE_SECONDS)
    if answer is None:
        return False
    citations = [citation.model_dump() for citation in answer.citations]
    try:
        await steps.note(NODE_FINAL_AGENT, STEP_TIMEOUT_PARTIAL_TEXT, status=STEP_COMPLETED)
        await stream_reply(ctx, answer.markdown, citations)
        await write_assistant_message(ctx, text=answer.markdown, citations=citations, started_at=started_at)
        # The bar closes full: the RM has a real answer, incomplete but written from real data and saying so itself.
        await progress.finish()
    except Exception:
        # Returning False rather than raising: the caller then writes the plain timeout reply, which has its own
        # guard, so a delivery that breaks here costs the RM the better reply and never the reply itself.
        logger.exception(
            "[WEBHOOK] salvaged_reply_write_failed chat_id=%s; falling back to the plain timeout reply", ctx.chat_id
        )
        return False
    record_output(span, readable_answer(answer.markdown, citations))
    set_attributes(span, {"app.turn.timeout_salvaged": True, "app.reply_length": len(answer.markdown)})
    return True


def _timed_out(exc: Exception, turn_limit: asyncio.Timeout | None) -> bool:
    """A node without a fallback ran out of time, or the whole turn did. A timeout while delivering the reply is a
    plain failure: the answer was ready."""
    if isinstance(exc, NodeTimeoutError):
        return True
    return isinstance(exc, TimeoutError) and turn_limit is not None and turn_limit.expired()


def _unfinished(steps: StepLogger, exc: Exception) -> list[str]:
    """What the turn could not complete, in the RM's words: the step that timed out, then the steps still open."""
    work = [unfinished_work(exc.node, exc.step_text)] if isinstance(exc, NodeTimeoutError) and exc.step_text else []
    for key, text in steps.running().items():
        item = unfinished_work(key, text)
        if item not in work:
            work.append(item)
    return work


async def _reply_timed_out(
    ctx: UniqueChatContext,
    span: Any,
    steps: StepLogger,
    progress: ProgressReporter,
    exc: Exception,
    *,
    event_name: str,
    t0: float,
    started_at: str,
) -> None:
    """The turn, or one node of it, ran past its limit: tell the RM which limit and what could not be completed."""
    node_timeout = isinstance(exc, NodeTimeoutError)
    limit = exc.seconds if node_timeout else settings.TURN_TIMEOUT_SECONDS
    unfinished = _unfinished(steps, exc)  # before the open steps are closed below
    logger.warning(
        "[WEBHOOK] turn_timed_out chat_id=%s event=%s scope=%s limit_s=%s duration_ms=%s unfinished=%s; "
        "sending the timeout reply",
        ctx.chat_id, event_name, f"node:{exc.node}" if node_timeout else "turn", limit, _elapsed_ms(t0), unfinished,
    )
    scope = f"node {exc.node}" if node_timeout else "the turn (TURN_TIMEOUT_SECONDS)"
    record_failure(span, exc, where=f"{scope} ran past its {limit:.0f}s limit; the RM is sent the timeout reply", kind="timeout")
    await steps.fail_running(lambda key, text: failed_step_text(key, text, STEP_REASON_TIMED_OUT))
    # Only the whole turn running out is answered from partial data. A single node past its own limit is a
    # different situation: the nodes that can carry on without it already do (app/graph/nodes/common.py), so one
    # that cannot is a step the turn genuinely depends on.
    if not node_timeout and TURN_TIMEOUT_SALVAGE_ENABLED:
        if await _reply_salvaged(ctx, span, steps, progress, started_at=started_at):
            return
    reply = timeout_reply(limit, unfinished, whole_request=not node_timeout)
    await _write_early_reply(ctx, span, progress, reply, started_at=started_at)


async def _write_early_reply(
    ctx: UniqueChatContext, span: Any, progress: ProgressReporter, reply: str, *, started_at: str
) -> None:
    """Close the progress bar and write the reply of a turn that ended early (stopped, timed out or failed).

    The reply is the root span's output, as for an answered turn: the Arize AX Sessions view and session evals read
    each turn's reply from there. It replaces the "ERROR: ..." output a failure set; the failure itself stays on the
    span's status and exception event."""
    record_output(span, reply)
    await progress.finish(failed=True)
    try:
        await write_assistant_message(ctx, text=reply, started_at=started_at)
    except Exception as exc:
        logger.exception("[WEBHOOK] early_reply_write_failed chat_id=%s; the RM sees no reply", ctx.chat_id)
        record_failure(span, exc, where="turn ended early and its reply could not be written")

