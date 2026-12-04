"""Finishes turns that were interrupted by a crash.

Why this exists: the webhook answers Unique with 200 straight away and runs the turn as a background task, so
when the process dies mid-turn Unique has already had its acknowledgement and will never deliver that event
again. Nothing outside this module would ever pick the turn back up.

What it does, every RUN_RECOVERY_INTERVAL_SECONDS and once at startup: look for checkpoint rows whose instance
stopped reporting, claim them (SELECT ... FOR UPDATE SKIP LOCKED, so two instances never take the same run),
re-enter the graph where the run left off and write the finished answer into the same assistant message the RM
is already looking at.

Every step is best-effort. A run that cannot be resumed is left alone: it is tried again until MAX_RESUME_ATTEMPTS
is used up, then marked failed and removed by the retention sweep.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid

from app.constants import RUN_RECOVERY_INTERVAL_SECONDS, RUN_STATUS_CANCELLED, RUN_STATUS_COMPLETED
from app.graph.runner import close_run, discard_run, resume_turn
from app.graph.serialization import state_from_json
from app.observability import query_context, start_trace
from app.services import checkpoint_store
from app.services.checkpoint_store import ClaimedRun
from app.services.llm_router import use_primary_model
from app.services.hitl import HitlBudget, current_hitl_budget
from app.services.llm_unique import use_unique_identity
from app.services.unique_cancellation import CancellationWatcher, TurnCancelledError, current_cancellation
from app.services.unique_chat import UniqueChatContext, current_chat_context, deliver_reply
from app.services.unique_progress import ProgressReporter
from app.utils.logger import logger, reset_correlation_id, set_correlation_id

# Identifies this process in the `claimed_by` column, so a stuck claim can be traced back to the instance.
INSTANCE_ID = f"{uuid.uuid4().hex[:12]}"


def _chat_context(raw: str) -> tuple[UniqueChatContext | None, str]:
    """Rebuild where the reply goes, and the model the RM had picked.

    Returns (None, "") when the stored context is unusable, which makes the run unresumable: without the chat and
    message ids there is nowhere to deliver an answer.
    """
    try:
        payload = json.loads(raw or "{}")
        if not payload.get("chat_id"):
            return None, ""
        # Only the dataclass's own fields; extras stored alongside it (the model) are picked out separately.
        fields = {key: payload.get(key, "") for key in UniqueChatContext.__dataclass_fields__}
        return UniqueChatContext(**fields), str(payload.get("requested_model") or "")
    except Exception:
        logger.warning("[RECOVERY] chat_context_unreadable; the run cannot be delivered", exc_info=True)
        return None, ""


async def _resume_one(run: ClaimedRun) -> bool:
    """Finish one claimed run and deliver its answer. Returns True when the run is done with."""
    ctx, model = _chat_context(run.chat_context_json)
    if ctx is None:
        await checkpoint_store.mark_failed(run.run_id, "no_chat_context")
        return True

    try:
        state = state_from_json(run.state_json)
    except Exception:
        logger.warning("[RECOVERY] state_unreadable run_id=%s; marking it failed", run.run_id, exc_info=True)
        await checkpoint_store.mark_failed(run.run_id, "unreadable_state")
        return True

    state["resume_from"] = run.resume_from

    # Keep the original correlation id so the resumed work lands in the same story as the turn that started it.
    token = set_correlation_id(run.correlation_id or str(uuid.uuid4()))
    # The identity, model and Stop watcher are context variables the original turn set and the dead process took
    # with it. They have to be re-established here or the resumed agents would call Unique as the wrong user,
    # on the wrong model, and would not notice that the RM had pressed Stop.
    cancellation_token = current_cancellation.set(CancellationWatcher(ctx))
    # Lets a resumed final answer stream live into the same message, as the original turn would have.
    chat_token = current_chat_context.set(ctx)
    # A fresh asking budget: the dead process took its own with it, and a resumed run may need to ask again.
    hitl_token = current_hitl_budget.set(HitlBudget())
    try:
        with use_primary_model(model), use_unique_identity(ctx.user_id, ctx.company_id), query_context(
            session_id=ctx.chat_id, user_id=ctx.user_id, user_name=ctx.user_name, user_email=ctx.email
        ), start_trace(
            input_value=run.user_message,
            attributes={"app.entrypoint": "recovery", "app.resume.from": run.resume_from, "app.resume.attempt": run.attempt},
        ):
            result, final_state = await resume_turn(
                session_id=ctx.chat_id,
                assistant_id=ctx.assistant_id,
                message=run.user_message,
                state=state,
                run_id=run.run_id,
            )
            # Written straight into the placeholder message the RM already has, with no extra step or notice:
            # from their side the answer simply arrives. Message.modify overwrites that message rather than
            # adding one, so even a resume that somehow ran twice cannot leave two answers in the chat. An answer
            # Unique streamed live is confirmed as Unique saved it; any other is delivered with our own rendering.
            await deliver_reply(
                ctx, text=result.reply, citations=result.citations,
                native=getattr(result, "native_reply", None), replay=False,
            )
            # The progress bar belongs to the process that died, so nothing in the resumed run touches it and it
            # is still sitting at whatever percentage that process reached. Filling it here is what makes the
            # answer look finished rather than abandoned when the RM next loads the chat.
            await ProgressReporter.adopted(ctx).finish()
    except TurnCancelledError:
        # The RM pressed Stop while this run was orphaned; there is nothing to finish and nothing to deliver.
        logger.info("[RECOVERY] run_cancelled run_id=%s chat_id=%s; dropping it", run.run_id, ctx.chat_id)
        await ProgressReporter.adopted(ctx).finish(failed=True)
        await close_run(run.run_id, state, RUN_STATUS_CANCELLED)
        return True
    except Exception as exc:
        # Left in place on purpose: the claim expires, the run is tried again, and after MAX_RESUME_ATTEMPTS the
        # claim step marks it failed.
        logger.warning(
            "[RECOVERY] resume_failed run_id=%s attempt=%s error=%s: %s; it will be retried once the claim expires",
            run.run_id, run.attempt, type(exc).__name__, exc, exc_info=True,
        )
        # The row is left as it is for the next attempt, so anything this attempt still had queued for it is
        # dropped rather than written over the snapshot that attempt will start from.
        discard_run(run.run_id)
        return False
    finally:
        current_cancellation.reset(cancellation_token)
        current_chat_context.reset(chat_token)
        current_hitl_budget.reset(hitl_token)
        reset_correlation_id(token)

    await close_run(run.run_id, final_state, RUN_STATUS_COMPLETED)
    logger.info(
        "[RECOVERY] run_resumed run_id=%s chat_id=%s from=%s attempt=%s reply_chars=%s",
        run.run_id, ctx.chat_id, run.resume_from, run.attempt, len(result.reply),
    )
    return True


async def recover_interrupted_runs(limit: int = 5) -> int:
    """Claim and finish interrupted runs. Never raises; returns how many were completed."""
    if not checkpoint_store.store_enabled():
        logger.debug("[RECOVERY] sweep_skipped reason=postgres_disabled")
        return 0
    try:
        claimed = await checkpoint_store.claim_interrupted_runs(INSTANCE_ID, limit=limit)
    except Exception as exc:
        logger.warning("[RECOVERY] claim_failed error=%s: %s; retrying on the next pass", type(exc).__name__, exc)
        return 0
    if not claimed:
        # One line per pass, so an idle sweeper can be told from one that is not running at all.
        logger.debug("[RECOVERY] sweep_pass instance=%s claimed=0; no interrupted runs", INSTANCE_ID)
        return 0

    logger.info("[RECOVERY] claimed runs=%s instance=%s", [run.run_id for run in claimed], INSTANCE_ID)
    completed = 0
    for run in claimed:
        try:
            if await _resume_one(run):
                completed += 1
        except Exception:  # last net: one bad run must never stop the others
            logger.exception("[RECOVERY] resume_crashed run_id=%s", run.run_id)
    return completed


async def start_recovery_sweeper() -> None:
    """Look for interrupted runs at startup, then every RUN_RECOVERY_INTERVAL_SECONDS. Runs until cancelled."""
    interval = max(30.0, RUN_RECOVERY_INTERVAL_SECONDS)
    logger.info("[RECOVERY] sweeper_started instance=%s interval_s=%s", INSTANCE_ID, interval)
    while True:
        with contextlib.suppress(Exception):
            await recover_interrupted_runs()
        await asyncio.sleep(interval)
