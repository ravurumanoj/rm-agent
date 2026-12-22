"""Builds and writes the compliance audit record of one turn (table query_audit).

AUDIT-DISABLED: nothing imports this module at present. Its two call sites in app/graph/runner.py are commented
out, and it reaches `QueryAudit` (commented out in app/db/models.py) via app/services/audit_store.py, so
importing it would raise ImportError. Left intact so re-enabling is only the three AUDIT-DISABLED blocks named
in app/db/models.py. Do not import it until then.

Two things it deliberately does not hold: what the RM asked and what the assistant replied. It stores the ids of
those messages instead, so the text stays in Unique and this table stays safe to keep for a year.

It is written for every way a turn can end — answered, stopped, timed out or failed — because a trail that only
records the successes is the wrong way round: a request blocked as unsafe, or a turn that broke mid-way, is
exactly what someone will come looking for.

Never raises. A record that cannot be built or written is logged and the turn carries on; auditing must never be
the reason an RM does not get an answer.

Writing is off when AUDIT_ENABLED is false, or when Postgres is disabled; nothing else about the turn changes.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any

from app.config import settings
from app.constants import (
    AUDIT_IMPORTANT_FIELDS,
    INTENT_UNSAFE,
    RUN_STATUS_COMPLETED,
)
from app.observability import correlation_fields, query_token_usage
from app.services import audit_store
from app.services.observability import answering_model
from app.utils.logger import logger


def _tool_counts(final_state: dict[str, Any]) -> dict[str, int]:
    """How often each tool was called across every agent that ran."""
    counts: Counter[str] = Counter()
    for result in (final_state.get("agent_results") or {}).values():
        for record in result.tool_calls:
            counts[record.tool_name] += 1
    return dict(counts)


def build_record(
    *,
    final_state: dict[str, Any] | None,
    metadata: dict[str, Any],
    chat_context: dict[str, Any],
    status: str,
    entrypoint: str,
    failure_kind: str | None,
) -> dict[str, Any]:
    """The audit row for one turn. `final_state` is None when the turn broke before producing one, and the row
    is still built: identity, pointers and how it ended are the parts that matter most in that case."""
    state = final_state or {}
    correlation = correlation_fields()
    decision = state.get("decision")
    verdict = state.get("sufficiency")
    plan = state.get("plan")
    entities = state.get("entities")
    intent = getattr(decision, "intent", "") or ""

    return {
        "correlation_id": correlation.get("correlation_id", ""),
        "trace_id": correlation.get("trace_id"),
        "occurred_at": datetime.now(timezone.utc),
        "entrypoint": entrypoint[:16],
        "user_id": str(metadata.get("user_id") or "")[:128],
        "user_name": str(metadata.get("display_name") or metadata.get("user_name") or "")[:256],
        "company_id": str(metadata.get("company_id") or "")[:128],
        "chat_id": str(state.get("session_id") or chat_context.get("chat_id") or "")[:128],
        "assistant_id": str(chat_context.get("assistant_id") or "")[:128],
        "user_message_id": str(chat_context.get("user_message_id") or "")[:128],
        "message_id": str(chat_context.get("message_id") or "")[:128],
        "intent": intent[:32],
        "outcome": str(state.get("outcome") or "")[:32],
        "status": status[:16],
        "failure_kind": failure_kind[:64] if failure_kind else None,
        "account_ids": list(entities.portfolio_ids) if entities else [],
        "agents_used": list(plan.agents) if plan else [],
        "tools_called": _tool_counts(state),
        "guardrail_triggered": intent == INTENT_UNSAFE or bool(verdict is not None and verdict.guardrail_issues),
        "guardrail_categories": list(verdict.guardrail_categories) if verdict is not None else [],
        "sufficiency_verdict": (getattr(verdict, "verdict", "") or "")[:16],
        "grounding_issue_count": len(verdict.grounding_issues) if verdict is not None else 0,
        # Not state["requested_model"] alone: that is empty whenever the RM did not pick a model, which is most
        # turns, and left the column blank on exactly the question it exists to answer (answering_model falls
        # back to the model that actually replied).
        "model": answering_model(state)[:64],
        "total_tokens": getattr(query_token_usage(), "total", 0) or 0,
    }


def _warn_missing(values: dict[str, Any]) -> None:
    """Name the important fields this record could not fill, so a thin row is visible rather than silent.

    None of them is mandatory — a turn that failed early genuinely has no intent or outcome — but a gap should
    be something you can find in the log, not something you discover during an audit.
    """
    missing = [field for field in AUDIT_IMPORTANT_FIELDS if not values.get(field)]
    if not missing:
        return
    level = logger.info if values.get("status") != RUN_STATUS_COMPLETED else logger.warning
    level(
        "[AUDIT] record_incomplete correlation_id=%s status=%s missing=%s; the row is written without them",
        values.get("correlation_id") or "-", values.get("status") or "-", missing,
    )


async def write(
    *,
    final_state: dict[str, Any] | None,
    metadata: dict[str, Any],
    chat_context: dict[str, Any],
    status: str,
    entrypoint: str = "",
    failure_kind: str | None = None,
) -> None:
    """Record one turn in the audit trail. No-op unless AUDIT_ENABLED and Postgres are on. Never raises."""
    if not settings.AUDIT_ENABLED:
        logger.debug("[AUDIT] record_skipped reason=AUDIT_ENABLED=false status=%s", status)
        return
    if not audit_store.store_enabled():
        logger.debug("[AUDIT] record_skipped reason=postgres_disabled status=%s", status)
        return
    try:
        values = build_record(
            final_state=final_state,
            metadata=metadata,
            chat_context=chat_context,
            status=status,
            entrypoint=entrypoint,
            failure_kind=failure_kind,
        )
    except Exception:
        logger.warning("[AUDIT] record_build_failed status=%s; no audit row written", status, exc_info=True)
        return

    if not values.get("correlation_id"):
        # Without it the row cannot be tied to anything, and correlation_id is NOT NULL UNIQUE.
        logger.warning("[AUDIT] record_skipped reason=no_correlation_id status=%s", status)
        return

    _warn_missing(values)
    try:
        rows = await audit_store.record(values)
        # rows=0 is the insert-only rule working as intended: this turn already had a record (a resumed turn
        # reaching an end twice), and the first one stands.
        logger.debug(
            "[AUDIT] record_written correlation_id=%s status=%s outcome=%s intent=%s agents=%s tools=%s rows=%s",
            values["correlation_id"], status, values.get("outcome") or "-", values.get("intent") or "-",
            values.get("agents_used") or [], values.get("tools_called") or {}, rows,
        )
    except Exception as exc:
        logger.warning(
            "[AUDIT] record_write_failed correlation_id=%s status=%s error=%s: %s; the turn is unaffected",
            values["correlation_id"], status, type(exc).__name__, exc,
        )
