"""Deletes rows that have outlived their retention period.

Self-contained and reusable: `purge_older_than` works on any model with a timestamp column, and RETENTION_TABLES
declares what this app keeps and for how long (the periods live in app/constants.py).

Two rules it follows throughout:
- Best-effort. A sweep that fails is logged and retried on the next pass; it can never block or fail a turn.
- Batched. Rows go in batches of RETENTION_DELETE_BATCH_SIZE so a large purge never holds a long lock on a table
  a live turn is reading.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, literal_column, select

from app.constants import (
    CHAT_SUMMARY_RETENTION_DAYS,
    CLIENT_CONTACT_RETENTION_DAYS,
    GRAPH_CHECKPOINT_RETENTION_DAYS,
    # AUDIT-DISABLED: QUERY_AUDIT_RETENTION_DAYS,
    RETENTION_DELETE_BATCH_SIZE,
    RETENTION_SWEEP_INTERVAL_HOURS,
)
from app.db import session as db_session
from app.db.calls import db_call
# AUDIT-DISABLED: QueryAudit dropped from this import; the model itself is commented out in app/db/models.py.
from app.db.models import ChatHistorySummary, ClientContact, GraphRunCheckpoint
from app.utils.logger import logger


@dataclass(frozen=True)
class RetentionRule:
    """One table's retention: delete rows whose `column` is older than `days`."""

    name: str
    model: Any
    column: Any
    days: int
    # True when the column is `timestamp without time zone` holding UTC, so the cutoff must be naive too;
    # comparing a naive column with an aware value makes the result depend on the server's timezone.
    naive_utc: bool = False


RETENTION_TABLES: tuple[RetentionRule, ...] = (
    RetentionRule("chat_history_summary", ChatHistorySummary, ChatHistorySummary.updated_at, CHAT_SUMMARY_RETENTION_DAYS),
    RetentionRule("client_contact", ClientContact, ClientContact.updated_at, CLIENT_CONTACT_RETENTION_DAYS),
    # AUDIT-DISABLED: there is no query_audit table to sweep.
    # The only deletion the audit trail ever sees; nothing else may change a row once it is written.
    # RetentionRule("query_audit", QueryAudit, QueryAudit.occurred_at, QUERY_AUDIT_RETENTION_DAYS),
    # Only interrupted runs ever get this old: a finished turn deletes its own row.
    RetentionRule(
        "graph_run_checkpoint", GraphRunCheckpoint, GraphRunCheckpoint.updated_at, GRAPH_CHECKPOINT_RETENTION_DAYS
    ),
)


def _cutoff(days: int, naive_utc: bool) -> datetime:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.replace(tzinfo=None) if naive_utc else moment


def _purge(rule: RetentionRule, cutoff: datetime, batch: int) -> int:
    """Delete expired rows in batches, returning how many went. Blocking; call it in a thread.

    The ctid sub-select is the standard Postgres way to cap a DELETE: it needs no primary key of its own, so the
    same code works for the single-column and composite-key tables alike.
    """
    deleted = 0
    # Safety stop: each batch removes the rows it matched, so this always terminates, but a cap means a
    # pathological case can never spin here instead of sleeping until the next sweep.
    for _ in range(1000):
        with db_session.session_scope() as session:
            doomed = (
                select(literal_column("ctid"))
                .select_from(rule.model)
                .where(rule.column < cutoff)
                .limit(batch)
                .scalar_subquery()
            )
            result = session.execute(
                delete(rule.model)
                .where(literal_column("ctid").in_(doomed))
                .execution_options(synchronize_session=False)
            )
            removed = result.rowcount or 0
        deleted += removed
        if removed < batch:  # the last batch was partial, so nothing expired is left
            break
    return deleted


async def purge_older_than(rule: RetentionRule, batch: int = RETENTION_DELETE_BATCH_SIZE) -> int:
    """Apply one retention rule. Raises on failure, so the caller decides how to report it."""
    cutoff = _cutoff(rule.days, rule.naive_utc)
    logger.debug(
        "[RETENTION] purge_started table=%s keep_days=%s cutoff=%s batch=%s",
        rule.name, rule.days, cutoff.isoformat(), batch,
    )
    return await db_call(f"retention.purge.{rule.name}", _purge, rule, cutoff, batch)


async def run_retention_sweep() -> dict[str, int]:
    """Apply every rule once. Never raises: a table that fails is logged and left for the next sweep."""
    if db_session.SessionLocal is None:
        logger.debug("[RETENTION] sweep_skipped reason=POSTGRES_ENABLED=false")
        return {}

    removed: dict[str, int] = {}
    for rule in RETENTION_TABLES:
        try:
            count = await purge_older_than(rule)
        except Exception as exc:
            logger.warning(
                "[RETENTION] purge_failed table=%s keep_days=%s error=%s: %s; retrying on the next sweep",
                rule.name, rule.days, type(exc).__name__, exc,
            )
            continue
        removed[rule.name] = count
        if count:
            logger.info("[RETENTION] purged table=%s rows=%s keep_days=%s", rule.name, count, rule.days)
    logger.info("[RETENTION] sweep_completed removed=%s", removed or "nothing")
    return removed


async def start_retention_sweeper() -> None:
    """Sweep once at startup, then every RETENTION_SWEEP_INTERVAL_HOURS. Runs until cancelled."""
    interval = max(1.0, RETENTION_SWEEP_INTERVAL_HOURS) * 3600
    logger.info(
        "[RETENTION] sweeper_started interval_hours=%s keep_days=%s",
        RETENTION_SWEEP_INTERVAL_HOURS, {rule.name: rule.days for rule in RETENTION_TABLES},
    )
    while True:
        with contextlib.suppress(Exception):  # run_retention_sweep handles its own errors; this is the last net
            await run_retention_sweep()
        await asyncio.sleep(interval)
