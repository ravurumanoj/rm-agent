"""Postgres store for the rolling chat-history summary (table chat_history_summary).

Self-contained: it only needs app.db. Both calls run the blocking SQLAlchemy work in a thread and RAISE on failure
(including when Postgres is disabled), so the caller decides how to degrade.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.dialects.postgresql import insert

from app.db import session as db_session
from app.db.calls import db_call
from app.db.models import ChatHistorySummary


@dataclass(frozen=True)
class StoredSummary:
    summary: str = ""
    summarized_turns: int = 0  # turns, from the start of the chat, that `summary` covers


def store_enabled() -> bool:
    return db_session.SessionLocal is not None


def _read(chat_id: str, assistant_id: str) -> StoredSummary:
    with db_session.session_scope() as session:
        row = session.get(ChatHistorySummary, (chat_id[:128], assistant_id[:128]))
        return StoredSummary(row.summary or "", row.summarized_turns or 0) if row else StoredSummary()


def _write(
    chat_id: str, assistant_id: str, user_id: str, user_name: str, correlation_id: str, summary: str,
    summarized_turns: int,
) -> None:
    values = {
        "chat_id": chat_id[:128],
        "assistant_id": assistant_id[:128],
        "user_id": user_id[:128],
        "user_name": user_name[:256],
        "correlation_id": correlation_id[:128],
        "summarized_turns": summarized_turns,
        "summary": summary,
        "updated_at": datetime.now(timezone.utc),
    }
    statement = insert(ChatHistorySummary).values(**values)
    statement = statement.on_conflict_do_update(
        index_elements=["chat_id", "assistant_id"],
        set_={key: statement.excluded[key] for key in values if key not in ("chat_id", "assistant_id")},
    )
    with db_session.session_scope() as session:
        session.execute(statement)


async def get_summary(chat_id: str, assistant_id: str) -> StoredSummary:
    """The stored summary of the chat; an empty one (0 turns) when the chat has none yet. Raises on failure."""
    if not store_enabled():
        raise RuntimeError("Postgres is disabled (POSTGRES_ENABLED=false)")
    return await db_call("history.get_summary", _read, chat_id, assistant_id)


async def save_summary(
    chat_id: str,
    assistant_id: str,
    *,
    user_id: str,
    user_name: str,
    correlation_id: str,
    summary: str,
    summarized_turns: int,
) -> None:
    """Create or overwrite the chat's summary row. Raises on failure."""
    if not store_enabled():
        raise RuntimeError("Postgres is disabled (POSTGRES_ENABLED=false)")
    await db_call(
        "history.save_summary",
        _write, chat_id, assistant_id, user_id, user_name, correlation_id, summary, summarized_turns,
    )
