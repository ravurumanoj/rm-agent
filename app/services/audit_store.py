"""Postgres store for the compliance audit trail (table query_audit).

AUDIT-DISABLED: nothing imports this module at present. The audit trail is off, and `QueryAudit` is commented
out in app/db/models.py, so importing this would raise ImportError. Left intact rather than commented out so
re-enabling is only the three AUDIT-DISABLED blocks named in app/db/models.py. Do not import it until then.

Self-contained: it only needs app.db. The write runs the blocking SQLAlchemy work in a thread and RAISES on
failure (including when Postgres is disabled), so the caller decides how to degrade.

Insert-only by design. There is no update call here and there should never be one: a record that can be changed
after the fact is not an audit trail. The only deletion is the retention sweep. A repeated correlation id — a
resumed turn reaching the end twice, say — is ignored rather than overwriting the first record.
"""

from __future__ import annotations

from sqlalchemy.dialects.postgresql import insert

from app.db import session as db_session
from app.db.calls import db_call
from app.db.models import QueryAudit


def store_enabled() -> bool:
    return db_session.SessionLocal is not None


def _write(values: dict) -> int:
    """Returns the rows inserted: 0 means this turn was already recorded and the duplicate was ignored."""
    # The first record of a turn is the one that stands; a later duplicate changes nothing.
    statement = insert(QueryAudit).values(**values).on_conflict_do_nothing(index_elements=["correlation_id"])
    with db_session.session_scope() as session:
        return session.execute(statement).rowcount or 0


async def record(values: dict) -> int:
    """Insert one audit row; returns 1, or 0 when the turn already had a record. Raises on failure, so the
    caller decides how to report it."""
    if not store_enabled():
        raise RuntimeError("Postgres is disabled (POSTGRES_ENABLED=false)")
    return await db_call("audit.record", _write, values)
