"""Postgres store for in-flight turns (table graph_run_checkpoint).

Self-contained: it only needs app.db and app.constants. Every call runs the blocking SQLAlchemy work in a thread
and RAISES on failure (including when Postgres is disabled), so the caller decides how to degrade.

A row exists only while its turn is running and is deleted the moment the turn finishes, so the table holds
in-flight runs and nothing else. A row that outlives its turn is a crashed one, and that is exactly what the
recovery sweeper looks for.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update

from app.constants import (
    MAX_RESUME_ATTEMPTS,
    RUN_CLAIM_EXPIRY_SECONDS,
    RUN_STALE_AFTER_SECONDS,
    RUN_STATUS_FAILED,
    RUN_STATUS_RESUMING,
    RUN_STATUS_RUNNING,
)
from app.db import session as db_session
from app.db.calls import db_call
from app.db.models import GraphRunCheckpoint
from app.utils.logger import logger

# A run that is still being worked on: the only state in which a progress checkpoint may be written. Once the row
# is terminal it stays terminal, so a background save that lands late can never make a finished turn resumable.
LIVE_RUN_STATUSES = (RUN_STATUS_RUNNING, RUN_STATUS_RESUMING)


@dataclass(frozen=True)
class ClaimedRun:
    """An interrupted run this instance has taken ownership of, detached from the database session."""

    run_id: str
    session_id: str
    user_message: str
    resume_from: str
    attempt: int
    state_json: str
    chat_context_json: str
    correlation_id: str


def store_enabled() -> bool:
    return db_session.SessionLocal is not None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _require_enabled() -> None:
    if not store_enabled():
        raise RuntimeError("Postgres is disabled (POSTGRES_ENABLED=false)")


# --- writes from the running turn ------------------------------------------------------------------------------


def _create(row: GraphRunCheckpoint) -> None:
    with db_session.session_scope() as session:
        session.add(row)


async def create_run(
    *,
    run_id: str,
    session_id: str,
    assistant_id: str,
    user_id: str,
    user_name: str,
    correlation_id: str,
    user_message: str,
    state_json: str,
    chat_context_json: str,
    model: str = "",
    attempt: int = 0,
) -> None:
    """Open the row for a turn that is starting. Raises on failure."""
    _require_enabled()
    now = _utcnow()
    row = GraphRunCheckpoint(
        run_id=run_id,
        session_id=session_id[:128],
        assistant_id=assistant_id[:128],
        user_id=user_id[:128],
        user_name=user_name[:256],
        correlation_id=correlation_id[:128],
        status=RUN_STATUS_RUNNING,
        resume_from="",
        model=model[:64],
        outcome="",
        current_stage=0,
        replan_count=0,
        attempt=attempt,
        user_message=user_message,
        state=state_json,
        chat_context=chat_context_json,
        claimed_by="",
        claimed_at=None,
        heartbeat_at=now,
        created_at=now,
        finished_at=None,
        updated_at=now,
    )
    logger.debug(
        "[CHECKPOINT] store_create run_id=%s session_id=%s attempt=%s state_bytes=%s chat_context_bytes=%s",
        run_id, session_id, attempt, len(state_json), len(chat_context_json),
    )
    await db_call("checkpoint.create_run", _create, row)


def _save(run_id: str, values: dict, statuses: tuple[str, ...] = ()) -> int:
    """A statement, not a loaded object: the state column holds the whole snapshot, and loading it only to
    overwrite it would read megabytes back for nothing. A row that is already gone updates nothing.

    `statuses`, when given, restricts the update to a row still in one of them. Returns the rows it changed, so
    the caller can tell "written" from "the row was gone or had already moved on".
    """
    with db_session.session_scope() as session:
        statement = update(GraphRunCheckpoint).where(GraphRunCheckpoint.run_id == run_id)
        if statuses:
            statement = statement.where(GraphRunCheckpoint.status.in_(statuses))
        result = session.execute(
            statement.values(**values).execution_options(synchronize_session=False)
        )
        return result.rowcount or 0


async def save_checkpoint(
    run_id: str, *, resume_from: str, current_stage: int, replan_count: int, state_json: str
) -> int:
    """Record progress at a stage boundary and refresh the heartbeat. Raises on failure.

    Returns the number of rows written: 0 means the run was already closed (or its row purged) and the
    checkpoint was deliberately dropped. The caller writes this in the background, so a save can arrive after
    the turn has ended; the status guard is what keeps such a save from reopening a finished run and handing it
    to the recovery sweeper.
    """
    _require_enabled()
    now = _utcnow()
    return await db_call(
        "checkpoint.save",
        _save,
        run_id,
        {
            "resume_from": resume_from[:32],
            "current_stage": current_stage,
            "replan_count": replan_count,
            "state": state_json,
            "status": RUN_STATUS_RUNNING,
            "heartbeat_at": now,
            "updated_at": now,
        },
        LIVE_RUN_STATUSES,
    )


async def finish_run(
    run_id: str, *, status: str, outcome: str = "", model: str = "", audit_state_json: str | None = None
) -> None:
    """Close the run.

    The row is NOT deleted: a finished turn is kept so it can still be inspected or audited, and the retention
    sweep removes it after GRAPH_CHECKPOINT_RETENTION_DAYS. `resume_from` is cleared and the status becomes
    terminal, so the recovery sweeper can never pick it up again.

    `audit_state_json` replaces the resumable snapshot with the trimmed record of what happened; passing None
    leaves whatever snapshot is there (used when the trim itself could not be produced). Raises on failure.
    """
    _require_enabled()
    now = _utcnow()
    values = {
        "status": status,
        "resume_from": "",
        "outcome": outcome[:32],
        "model": model[:64],
        "finished_at": now,
        "updated_at": now,
    }
    if audit_state_json is not None:
        values["state"] = audit_state_json
    rows = await db_call("checkpoint.finish_run", _save, run_id, values)
    logger.debug(
        "[CHECKPOINT] store_finish run_id=%s status=%s rows=%s audit_state=%s",
        run_id, status, rows, audit_state_json is not None,
    )


async def mark_failed(run_id: str, reason: str) -> None:
    """Give up on a run. It stays for the purge so the failure is visible until then. Raises on failure.

    `reason` is written over `claimed_by`: a failed run has no owner any more, and keeping why it failed next to
    it is worth more than the id of the instance that last held it.
    """
    _require_enabled()
    now = _utcnow()
    rows = await db_call(
        "checkpoint.mark_failed",
        _save,
        run_id,
        {
            "status": RUN_STATUS_FAILED,
            "resume_from": "",
            "finished_at": now,
            "updated_at": now,
            "claimed_by": reason[:64],
        },
    )
    logger.info("[CHECKPOINT] run_failed run_id=%s reason=%s rows=%s", run_id, reason, rows)


# --- recovery ---------------------------------------------------------------------------------------------------


def _claim(instance_id: str, limit: int) -> list[ClaimedRun]:
    """Take ownership of up to `limit` interrupted runs.

    SELECT ... FOR UPDATE SKIP LOCKED is what makes this safe with several instances running: each one locks the
    rows it takes and skips the rows another is already holding, so no run is ever resumed twice.
    """
    now = _utcnow()
    stale_before = now - timedelta(seconds=RUN_STALE_AFTER_SECONDS)
    claim_before = now - timedelta(seconds=RUN_CLAIM_EXPIRY_SECONDS)
    claimed: list[ClaimedRun] = []

    logger.debug(
        "[RECOVERY] claim_scan instance=%s limit=%s stale_before=%s claim_before=%s",
        instance_id, limit, stale_before.isoformat(), claim_before.isoformat(),
    )
    with db_session.session_scope() as session:
        rows = (
            session.execute(
                select(GraphRunCheckpoint)
                .where(
                    or_(
                        # The owning instance stopped reporting: it is gone.
                        (GraphRunCheckpoint.status == RUN_STATUS_RUNNING)
                        & (GraphRunCheckpoint.heartbeat_at < stale_before),
                        # An instance claimed it for a resume and then died too.
                        (GraphRunCheckpoint.status == RUN_STATUS_RESUMING)
                        & (GraphRunCheckpoint.claimed_at < claim_before),
                    )
                )
                .order_by(GraphRunCheckpoint.updated_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
            .scalars()
            .all()
        )

        for row in rows:
            if not row.resume_from:
                # Interrupted before it reached its first boundary: there is no progress to resume, and re-running
                # from the start would repeat work the RM was never told about. Fail it and let the purge take it.
                row.status = RUN_STATUS_FAILED
                row.updated_at = now
                logger.info("[RECOVERY] run_not_resumable run_id=%s reason=no_checkpoint_boundary", row.run_id)
                continue
            if row.attempt >= MAX_RESUME_ATTEMPTS:
                row.status = RUN_STATUS_FAILED
                row.updated_at = now
                logger.warning(
                    "[RECOVERY] run_gave_up run_id=%s attempts=%s/%s; left for the purge",
                    row.run_id, row.attempt, MAX_RESUME_ATTEMPTS,
                )
                continue

            row.status = RUN_STATUS_RESUMING
            row.attempt += 1
            row.claimed_by = instance_id[:64]
            row.claimed_at = now
            row.heartbeat_at = now
            row.updated_at = now
            claimed.append(
                ClaimedRun(
                    run_id=row.run_id,
                    session_id=row.session_id,
                    user_message=row.user_message,
                    resume_from=row.resume_from,
                    attempt=row.attempt,
                    state_json=row.state,
                    chat_context_json=row.chat_context,
                    correlation_id=row.correlation_id,
                )
            )
    return claimed


async def claim_interrupted_runs(instance_id: str, limit: int = 3) -> list[ClaimedRun]:
    """Claim interrupted runs for this instance. Raises on failure."""
    _require_enabled()
    return await db_call("checkpoint.claim", _claim, instance_id, limit)
