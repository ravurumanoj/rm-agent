"""Entry point used by routes, streaming and the webhook: runs one turn through the workflow graph.

Short-term memory between turns is in-process only (app/services/checkpointer.py). What the assistant asked on
an earlier turn is otherwise recovered from the Unique chat history, which every instance reads for itself.

A turn started with a `resume_context` also opens a row in the checkpoint store and saves its progress at every
stage boundary. Those saves are written in the background (app/utils/background.py), in order, so no part of the
turn ever waits for the database; they are drained before the row is closed. The row is marked terminal on every
way out of the turn — answered, stopped, timed out or failed — so what survives as resumable is only a turn whose
process died. app/services/recovery.py picks those up.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from app.config import settings
from app.constants import (
    CHECKPOINT_DRAIN_TIMEOUT_SECONDS,
    ENTRYPOINT_RECOVERY,
    GRAPH_RECURSION_LIMIT,
    RUN_STATUS_CANCELLED,
    RUN_STATUS_COMPLETED,
    RUN_STATUS_FAILED,
    RUN_STATUS_TIMED_OUT,
)
from app.graph.builder import get_compiled_graph
from app.graph.nodes.common import NodeTimeoutError
from app.graph.resume import resume_target
from app.graph.salvage import record_state
from app.graph.serialization import state_to_audit_json, state_to_json
from app.graph.state import GraphState
from app.schemas.evaluation import EvaluationContext
from app.schemas.internal import TurnResult
from app.schemas.orchestrator import PendingClarification
# AUDIT-DISABLED: query_audit dropped from this import along with the two write calls below.
from app.services import checkpoint_store  # , query_audit
from app.services.checkpointer import in_memory_checkpointer
from app.services.evaluation import create_default_evaluation_manager
from app.services.unique_cancellation import TurnCancelledError
from app.observability import get_correlation_id, query_context, set_current_attributes
from app.services.observability import answering_model, audit_query, record_query_outcome
from app.utils.background import BackgroundWriter
from app.utils.logger import logger, preview


# --- short-term memory between turns -----------------------------------------------------------------------------


def _load_session(session_id: str, history_block: str) -> tuple[str, PendingClarification | None]:
    """Restore short-term memory: conversation history and any clarification awaiting an answer.

    In-process only. On another instance the snapshot is empty and the orchestrator works the follow-up out from
    the Unique chat history instead, which every instance reads for itself.
    """
    if not settings.GRAPH_CHECKPOINTER_ENABLED:
        logger.debug("[MEMORY] session_load_skipped session_id=%s reason=GRAPH_CHECKPOINTER_ENABLED=false", session_id)
        return history_block, None

    snapshot = in_memory_checkpointer.load_snapshot(session_id)
    pending_raw = snapshot.get("pending_clarification")
    pending = PendingClarification.model_validate(pending_raw) if pending_raw else None
    history = history_block if history_block.strip() else in_memory_checkpointer.build_history_block(session_id)
    logger.debug(
        "[MEMORY] session_loaded session_id=%s snapshot=%s last_outcome=%s pending_clarification=%s "
        "history_source=%s history_chars=%s",
        session_id, bool(snapshot), snapshot.get("outcome", "-") or "-", pending is not None,
        "unique" if history_block.strip() else "in_process", len(history),
    )
    return history, pending


def _write_session(session_id: str, message: str, final_state: GraphState) -> None:
    new_pending = final_state.get("new_pending_clarification")
    plan = final_state.get("plan")
    in_memory_checkpointer.save_snapshot(
        session_id,
        {
            "outcome": final_state.get("outcome", ""),
            "execution_mode": plan.mode if plan else "",
            "replan_count": final_state.get("replan_count", 0),
            "last_reply": final_state.get("final_output", ""),
            "pending_clarification": new_pending.model_dump() if new_pending else None,
        },
    )
    in_memory_checkpointer.append_turn(
        session_id, user_message=message, assistant_message=final_state.get("final_output", "")
    )


def _persist_session(session_id: str, message: str, final_state: GraphState) -> None:
    """Save the turn, retrying once; if it still fails, the answer is delivered anyway and only resume is lost."""
    if not settings.GRAPH_CHECKPOINTER_ENABLED:
        logger.debug("[MEMORY] session_save_skipped session_id=%s reason=GRAPH_CHECKPOINTER_ENABLED=false", session_id)
        return
    for attempt in (1, 2):
        try:
            _write_session(session_id, message, final_state)
            logger.debug(
                "[MEMORY] session_saved session_id=%s attempt=%s outcome=%s pending_clarification=%s reply_chars=%s",
                session_id, attempt, final_state.get("outcome", "-") or "-",
                final_state.get("new_pending_clarification") is not None, len(final_state.get("final_output", "")),
            )
            return
        except Exception:
            if attempt == 2:
                logger.exception(
                    "[GRAPH] checkpoint_write_failed session_id=%s; answering anyway, resume unavailable", session_id
                )


# --- running the graph -------------------------------------------------------------------------------------------


# One writer per in-flight run, so a turn's checkpoint saves never wait for the database on the RM's critical
# path. They still run in order and are drained before the run's row is closed; keyed by run id because both
# endings reach it from different places (run_turn's finally, and recovery's close_run after delivery).
_checkpoint_writers: dict[str, BackgroundWriter] = {}


def _checkpoint_writer(run_id: str) -> BackgroundWriter:
    writer = _checkpoint_writers.get(run_id)
    if writer is None:
        writer = BackgroundWriter(f"checkpoint:{run_id[:8]}", log=logger)
        _checkpoint_writers[run_id] = writer
    return writer


async def _drain_checkpoints(run_id: str) -> None:
    """Let the run's queued saves finish before its row is closed, so none of them lands on a closed row."""
    writer = _checkpoint_writers.pop(run_id, None)
    if writer is None:
        return
    if writer.pending:
        logger.debug("[CHECKPOINT] draining run_id=%s queued=%s", run_id, writer.pending)
    await writer.drain(timeout=CHECKPOINT_DRAIN_TIMEOUT_SECONDS)


def _forget_run(run_id: str, *, cancel: bool) -> None:
    writer = _checkpoint_writers.pop(run_id, None)
    if writer is not None and cancel:
        writer.cancel()


def discard_run(run_id: str) -> None:
    """Drop a run's queued saves without waiting: another attempt owns the row now and must not be written over."""
    _forget_run(run_id, cancel=True)


def release_run(run_id: str) -> None:
    """Stop tracking the run but let its queued saves finish: the turn is leaving this process, and the further
    along the row is left, the less the instance that picks it up has to run again."""
    _forget_run(run_id, cancel=False)


def _save_checkpoint(run_id: str, state: GraphState) -> None:
    """Queue this stage boundary to be saved, and return at once: the turn never waits for the database.

    Serialising the state and writing it is the slowest thing the graph loop does, and nothing in the turn needs
    its result — it only decides whether a turn whose process dies can be finished by another instance. So it is
    handed to the run's background writer, which keeps the saves in order (an older snapshot can never overwrite
    a newer one) and is drained before the row is closed.
    """
    target = resume_target(state)
    if not target:
        return
    stage = state.get("current_stage", 0)
    # A shallow copy taken now: the graph moves on to the next super-step while this one is being serialised.
    snapshot = dict(state)
    _checkpoint_writer(run_id).submit(
        lambda: _write_checkpoint(run_id, snapshot, target, stage), label=f"{target}@stage{stage}"
    )
    logger.debug("[CHECKPOINT] queued run_id=%s resume_from=%s stage=%s", run_id, target, stage)


async def _write_checkpoint(run_id: str, state: GraphState, target: str, stage: int) -> None:
    """The queued save. Best-effort: a failed save costs only the ability to resume this turn."""
    try:
        state_json = await asyncio.to_thread(state_to_json, state)
        rows = await checkpoint_store.save_checkpoint(
            run_id,
            resume_from=target,
            current_stage=stage,
            replan_count=state.get("replan_count", 0),
            state_json=state_json,
        )
        if rows:
            logger.debug(
                "[CHECKPOINT] saved run_id=%s resume_from=%s stage=%s bytes=%s", run_id, target, stage, len(state_json)
            )
        else:
            # The run was closed (or its row purged) before this save landed. Expected on the last boundary of a
            # fast turn; anything else means the row went missing under a live run.
            logger.debug(
                "[CHECKPOINT] save_ignored run_id=%s resume_from=%s stage=%s; the run is no longer live",
                run_id, target, stage,
            )
    except Exception as exc:
        logger.warning(
            "[CHECKPOINT] save_failed run_id=%s resume_from=%s error=%s: %s; the turn continues without it",
            run_id, target, type(exc).__name__, exc,
        )


async def _stream_graph(initial_state: GraphState, run_id: str | None) -> GraphState:
    """Run the graph to the end, checkpointing at each stage boundary. Returns the final state.

    stream_mode="values" yields the whole state after every super-step, which is what makes checkpointing
    possible without any node having to know about it.
    """
    final_state: GraphState = initial_state
    record_state(initial_state)
    steps = 0
    async for state in get_compiled_graph().astream(
        initial_state, config={"recursion_limit": GRAPH_RECURSION_LIMIT}, stream_mode="values"
    ):
        final_state = state
        steps += 1
        # Noted before the checkpoint: if the turn's limit expires it is cancelled mid-await, and this is the
        # only record of how far it had got (app/graph/salvage.py).
        record_state(state)
        logger.debug(
            "[GRAPH] super_step=%s stage=%s phase=%s outcome=%s trace=%s",
            steps, state.get("current_stage", 0), state.get("phase", "-"), state.get("outcome", "-") or "-",
            state.get("node_trace", []),
        )
        if run_id:
            _save_checkpoint(run_id, state)  # queued, not awaited: see _save_checkpoint
    return final_state


async def _open_run(
    *,
    session_id: str,
    assistant_id: str,
    message: str,
    metadata: dict[str, Any],
    initial_state: GraphState,
    resume_context: dict[str, Any],
    model: str = "",
) -> str | None:
    """Open a checkpoint row for this turn. Returns the run id, or None when the turn cannot be checkpointed."""
    if not checkpoint_store.store_enabled():
        logger.debug(
            "[CHECKPOINT] run_not_opened session_id=%s reason=postgres_disabled; this turn cannot be resumed",
            session_id,
        )
        return None
    run_id = str(uuid.uuid4())
    try:
        await checkpoint_store.create_run(
            run_id=run_id,
            session_id=session_id,
            assistant_id=assistant_id,
            user_id=str(metadata.get("user_id") or ""),
            user_name=str(metadata.get("display_name") or metadata.get("user_name") or metadata.get("email") or ""),
            correlation_id=get_correlation_id(),
            user_message=message,
            state_json=await asyncio.to_thread(state_to_json, initial_state),
            chat_context_json=json.dumps(resume_context, default=str),
            model=model,
        )
    except Exception as exc:
        logger.warning(
            "[CHECKPOINT] open_failed session_id=%s error=%s: %s; this turn cannot be resumed if it is interrupted",
            session_id, type(exc).__name__, exc,
        )
        return None
    logger.info("[CHECKPOINT] run_opened run_id=%s session_id=%s", run_id, session_id)
    return run_id


async def _close_run(run_id: str | None, state: GraphState | None, status: str) -> None:
    """Mark the run terminal. Never raises.

    The row is kept, not deleted, so the finished turn can still be inspected. Its resumable snapshot is swapped
    for the trimmed audit record, `resume_from` is cleared and the status becomes terminal, so the recovery
    sweeper will never look at it again. The retention sweep removes it a day later.
    """
    if not run_id:
        return
    # The queued saves go in first: this call replaces the snapshot they write, and a save landing after it would
    # put a finished turn back in front of the recovery sweeper. The store refuses such a save as well, so even a
    # drain that times out cannot reopen the run.
    await _drain_checkpoints(run_id)
    audit_json: str | None = None
    outcome, model = "", answering_model(state)
    if state is not None:
        outcome = str(state.get("outcome") or "")
        try:
            audit_json = await asyncio.to_thread(state_to_audit_json, state)
        except Exception:
            # Keeping the untrimmed snapshot is worse than nothing but better than losing the row's record;
            # the retention sweep clears it either way.
            logger.warning("[CHECKPOINT] audit_trim_failed run_id=%s; keeping the last snapshot", run_id, exc_info=True)
    try:
        await checkpoint_store.finish_run(
            run_id, status=status, outcome=outcome, model=model, audit_state_json=audit_json
        )
        logger.debug("[CHECKPOINT] run_closed run_id=%s status=%s outcome=%s", run_id, status, outcome or "-")
    except Exception as exc:
        logger.warning(
            "[CHECKPOINT] close_failed run_id=%s status=%s error=%s: %s; the row is left for the retention sweep",
            run_id, status, type(exc).__name__, exc,
        )


async def _evaluate(message: str, final_state: GraphState, session_id: str) -> list[dict[str, Any]]:
    context = EvaluationContext(
        question=message,
        answer=final_state.get("final_output", ""),
        citations=final_state.get("citations", []),
        metadata={"session_id": session_id, "outcome": final_state.get("outcome", "")},
    )
    results = await create_default_evaluation_manager(fail_open=True).run(context)
    return [
        {
            "name": result.name,
            "passed": result.passed,
            "score": result.score,
            "severity": result.severity.value,
            "summary": result.summary,
            "details": result.details,
        }
        for result in results
    ]


async def _finish_turn(
    *,
    session_id: str,
    message: str,
    final_state: GraphState,
    started: float,
    resumed: bool = False,
) -> TurnResult:
    """Everything that follows a completed graph run: evaluation, memory, the outcome record and the audit line."""
    evaluations = await _evaluate(message, final_state, session_id)
    _persist_session(session_id, message, final_state)
    result = TurnResult(
        reply=final_state.get("final_output", ""),
        citations=final_state.get("citations", []),
        evaluations=evaluations,
        native_reply=final_state.get("native_reply"),
    )
    logger.info(
        "[GRAPH] turn_completed session_id=%s resumed=%s duration_ms=%s outcome=%s replans=%s citations=%s "
        "evaluations_failed=%s trace=%s reply=%s",
        session_id, resumed, int((time.perf_counter() - started) * 1000), final_state.get("outcome", ""),
        final_state.get("replan_count", 0), len(result.citations),
        [item["name"] for item in evaluations if not item.get("passed", True)],
        final_state.get("node_trace", []), preview(result.reply),
    )
    signals = record_query_outcome(final_state)
    # audit_query(question=message, final_state=final_state, signals=signals)
    return result


async def run_turn(
    session_id: str,
    message: str,
    *,
    tool_outputs: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    history_block: str = "",
    assistant_id: str = "",
    requested_model: str = "",
    entrypoint: str = "",
    resume_context: dict[str, Any] | None = None,
    mcp_servers: list[dict[str, Any]] | None = None,
) -> TurnResult:
    """Run one RM message through the orchestrator graph and return reply, citations and evaluations.

    One query = one trace: the caller (webhook, /agent/chat, /agent/stream) opens the root span with start_trace,
    so it also covers the work around the turn (history load, reply delivery). The outcome and the reply are
    recorded on that span; the correlation id bound here is on every span and log line.

    `resume_context` is where a reply would have to be delivered if this turn were interrupted and picked up by
    another instance (the Unique chat context). Passing it is what turns checkpointing on for the turn; without
    it a crashed turn cannot be finished, because there would be nowhere to send the answer.

    `mcp_servers` are the MCP tools Unique resolved for the turn (webhook payload.mcpServers); they go into the
    state, and so into every checkpoint, so a resumed run uses the same tools.
    """
    metadata = metadata or {}
    user_id = str(metadata.get("user_id") or "")
    with query_context(session_id=session_id, user_id=user_id):
        set_current_attributes({"app.query.history_present": bool(history_block.strip())})
        started = time.perf_counter()
        logger.debug(
            "[GRAPH] turn_input session_id=%s message=%s metadata=%s history=%s",
            session_id, preview(message), preview(metadata), preview(history_block),
        )
        if tool_outputs:
            logger.warning("[GRAPH] tool_outputs_ignored count=%s; agents fetch their own data", len(tool_outputs))

        run_id: str | None = None
        last_state: GraphState | None = None
        status = RUN_STATUS_FAILED  # overwritten on every other way out; a crash never reaches the finally at all
        failure_kind: str | None = None
        audited = True  # cleared only on shutdown, where the turn is not over and will be audited when resumed
        try:
            history, pending = _load_session(session_id, history_block)
            initial_state: GraphState = {
                "session_id": session_id,
                "user_message": message,
                "history_block": history,
                "metadata": metadata,
                "chat_context": resume_context or {},
                "requested_model": requested_model,
                "mcp_servers": mcp_servers or [],
                "pending_clarification": pending,
                "replan_count": 0,
                "hitl_rounds": 0,
                "current_stage": 0,
                "agent_results": {},
            }
            if resume_context:
                run_id = await _open_run(
                    session_id=session_id,
                    assistant_id=assistant_id,
                    message=message,
                    metadata=metadata,
                    initial_state=initial_state,
                    resume_context=resume_context,
                    model=requested_model,
                )
            else:
                logger.debug(
                    "[CHECKPOINT] run_not_opened session_id=%s reason=no_resume_context; there would be nowhere to "
                    "deliver the answer of a turn picked up by another instance", session_id,
                )

            final_state = await _stream_graph(initial_state, run_id)
            last_state = final_state  # kept for the audit record even if the post-processing below fails
            result = await _finish_turn(
                session_id=session_id, message=message, final_state=final_state, started=started
            )
            status = RUN_STATUS_COMPLETED
            return result
        except asyncio.CancelledError:
            # The process is being shut down, typically SIGTERM on a rolling deploy. This is NOT a failed turn
            # and must not be recorded as one: CancelledError derives from BaseException, so it reaches neither
            # `except Exception` below nor any other handler, but the `finally` would still run and mark the row
            # terminal — and a terminal row is never resumed. Dropping the run id makes that close a no-op, so
            # the row stays `running` with its last heartbeat and the recovery sweeper finishes the turn on
            # another instance.
            logger.warning(
                "[GRAPH] turn_interrupted session_id=%s run_id=%s duration_ms=%s; the process is shutting down, "
                "leaving the run resumable",
                session_id, run_id or "-", int((time.perf_counter() - started) * 1000),
            )
            if run_id:
                # The row has to stay resumable, so it is not closed and its queued saves are left to finish on
                # their own: each one that lands is progress the instance that picks this run up need not repeat.
                release_run(run_id)
            run_id, audited = None, False
            raise
        except TurnCancelledError as exc:
            status, failure_kind = RUN_STATUS_CANCELLED, f"stopped_before_{exc.node}"
            # Not a failure: the RM pressed Stop. Nothing is evaluated or saved for a turn that was not answered.
            logger.info(
                "[GRAPH] turn_stopped session_id=%s duration_ms=%s before_node=%s; the RM pressed Stop",
                session_id, int((time.perf_counter() - started) * 1000), exc.node,
            )
            raise
        except NodeTimeoutError as exc:
            status, failure_kind = RUN_STATUS_TIMED_OUT, f"node_timeout_{exc.node}"
            logger.warning(
                "[GRAPH] turn_timed_out session_id=%s duration_ms=%s node=%s limit_s=%s message=%s",
                session_id, int((time.perf_counter() - started) * 1000), exc.node, exc.seconds, preview(message),
            )
            raise
        except Exception as exc:
            # A type name, never the message: an exception message can quote the content this trail must not hold.
            failure_kind = type(exc).__name__
            # The caller's root span records the failure (with where it happened) when the exception reaches it.
            logger.exception(
                "[GRAPH] turn_failed session_id=%s duration_ms=%s message=%s",
                session_id, int((time.perf_counter() - started) * 1000), preview(message),
            )
            raise
        finally:
            # Every way out of this block except cancellation means the RM has been given a reply of some kind,
            # so there is nothing left to resume: the row is marked terminal and kept for inspection until the
            # retention sweep. A turn whose process is killed never reaches here at all, and one whose process
            # is shut down gracefully has cleared run_id above; both stay resumable.
            await _close_run(run_id, last_state, status)
            # AUDIT-DISABLED: no row is written while the query_audit table is out of the schema.
            # if audited:
            #     # Written on every ending, not just the good one: a turn blocked as unsafe, stopped or broken is
            #     # exactly what an audit trail exists to show.
            #     await query_audit.write(
            #         final_state=last_state,
            #         metadata=metadata,
            #         chat_context=resume_context or {},
            #         status=status,
            #         entrypoint=entrypoint,
            #         failure_kind=failure_kind,
            #     )


async def resume_turn(
    *,
    session_id: str,
    assistant_id: str,
    message: str,
    state: GraphState,
    run_id: str,
) -> tuple[TurnResult, GraphState]:
    """Finish a turn that was interrupted, re-entering the graph at the node recorded in `state["resume_from"]`.

    Returns the reply and the final state, so the caller can close the row with the right audit record once the
    reply has actually been delivered. The row is deliberately NOT closed here: it has to outlive this call until
    the RM has the answer, and if this raises it must stay resumable so the run can be tried once more.
    """
    metadata = state.get("metadata") or {}
    user_id = str(metadata.get("user_id") or "")
    with query_context(session_id=session_id, user_id=user_id):
        started = time.perf_counter()
        logger.info(
            "[RESUME] turn_resuming session_id=%s run_id=%s from=%s stage=%s message=%s",
            session_id, run_id, state.get("resume_from", ""), state.get("current_stage", 0), preview(message),
        )
        last_state: GraphState | None = state
        status, failure_kind, audited = RUN_STATUS_FAILED, None, True
        try:
            final_state = await _stream_graph(state, run_id)
            last_state = final_state
            result = await _finish_turn(
                session_id=session_id, message=message, final_state=final_state, started=started, resumed=True
            )
            status = RUN_STATUS_COMPLETED
            return result, final_state
        except asyncio.CancelledError:
            # Shutting down mid-resume: the run stays claimable and is audited when it is picked up again.
            audited = False
            raise
        except TurnCancelledError as exc:
            # The RM pressed Stop, so this run really is over and gets its record.
            status, failure_kind = RUN_STATUS_CANCELLED, f"stopped_before_{exc.node}"
            raise
        except Exception:
            # A failed resume is NOT over: the claim expires and it is tried again. Writing a record now would
            # pin "failed" on a turn that may yet succeed, and the trail is insert-only, so it could never be
            # corrected. The record is written by whichever attempt reaches an end.
            audited = False
            raise
        # AUDIT-DISABLED: this whole `finally` was only the audit write, so it goes with it. The try keeps its
        # except clauses, so removing the clause is valid; uncomment all of it together to restore.
        # finally:
        #     if audited:
        #         await query_audit.write(
        #             final_state=last_state,
        #             metadata=metadata,
        #             chat_context=state.get("chat_context") or {},
        #             status=status,
        #             entrypoint=ENTRYPOINT_RECOVERY,
        #             failure_kind=failure_kind,
        #         )


async def close_run(run_id: str, state: GraphState | None = None, status: str = RUN_STATUS_COMPLETED) -> None:
    """Close a resumed run's row once its reply has been delivered. Never raises."""
    await _close_run(run_id, state, status)
