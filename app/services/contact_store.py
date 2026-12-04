"""Postgres store for account-ID-to-client-email mappings (table client_contact).

Self-contained: it only needs app.db. Every call runs the blocking SQLAlchemy work in a thread and RAISES on
failure (including when Postgres is disabled), so the caller decides how to degrade.

Every mapping is private to one RM (`user_id`). Nothing is ever deleted: removing or replacing an address flips
it to is_active=false and stamps superseded_at, so the chat and message it came from stay inspectable and any
change can be undone.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.db import session as db_session
from app.db.calls import db_call
from app.db.models import ClientContact


def store_enabled() -> bool:
    return db_session.SessionLocal is not None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _require_enabled() -> None:
    if not store_enabled():
        raise RuntimeError("Postgres is disabled (POSTGRES_ENABLED=false)")


def _normalise(account_id: str, email: str = "") -> tuple[str, str]:
    return account_id.strip()[:128], email.strip().lower()[:320]


# --- reads --------------------------------------------------------------------------------------------------------


def _read(user_id: str, account_ids: list[str]) -> dict[str, list[str]]:
    wanted = [account_id.strip()[:128] for account_id in account_ids if account_id.strip()]
    if not wanted:
        return {}
    with db_session.session_scope() as session:
        rows = (
            session.execute(
                select(ClientContact.account_id, ClientContact.email)
                .where(
                    ClientContact.user_id == user_id[:128],
                    ClientContact.account_id.in_(wanted),
                    ClientContact.is_active.is_(True),
                )
                .order_by(ClientContact.account_id, ClientContact.created_at)
            )
            .all()
        )
    found: dict[str, list[str]] = defaultdict(list)
    for account_id, email in rows:
        found[account_id].append(email)
    return dict(found)


async def get_emails(user_id: str, account_ids: list[str]) -> dict[str, list[str]]:
    """Active emails per account for this RM; accounts with none are simply absent. Raises on failure."""
    _require_enabled()
    return await db_call("contact.get_emails", _read, user_id, account_ids)


# --- writes -------------------------------------------------------------------------------------------------------


def _deactivate(session, user_id: str, account_id: str, email: str | None) -> int:
    """Flip the matching active rows to superseded. `email=None` supersedes every address for the account."""
    now = _utcnow()
    conditions = [
        ClientContact.user_id == user_id[:128],
        ClientContact.account_id == account_id,
        ClientContact.is_active.is_(True),
    ]
    if email is not None:
        conditions.append(ClientContact.email == email)
    result = session.execute(
        update(ClientContact)
        .where(*conditions)
        .values(is_active=False, superseded_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


def _add(user_id: str, account_id: str, email: str, chat_id: str, message_id: str, correlation_id: str) -> None:
    """Add an address, or refresh it when this RM already has the identical one (idempotent re-statement)."""
    account_id, email = _normalise(account_id, email)
    now = _utcnow()
    with db_session.session_scope() as session:
        existing = session.execute(
            select(ClientContact).where(
                ClientContact.user_id == user_id[:128],
                ClientContact.account_id == account_id,
                ClientContact.email == email,
                ClientContact.is_active.is_(True),
            )
        ).scalar_one_or_none()
        if existing is not None:
            existing.updated_at = now
            existing.chat_id = chat_id[:128]
            existing.message_id = message_id[:128]
            existing.correlation_id = correlation_id[:128]
            return
        session.add(
            ClientContact(
                user_id=user_id[:128],
                account_id=account_id,
                email=email,
                is_active=True,
                chat_id=chat_id[:128],
                message_id=message_id[:128],
                correlation_id=correlation_id[:128],
                created_at=now,
                updated_at=now,
                superseded_at=None,
            )
        )


def _replace(user_id: str, account_id: str, email: str, chat_id: str, message_id: str, correlation_id: str) -> None:
    """Supersede every address the account has and store this one instead, in a single transaction."""
    account_id, email = _normalise(account_id, email)
    now = _utcnow()
    with db_session.session_scope() as session:
        _deactivate(session, user_id, account_id, None)
        session.add(
            ClientContact(
                user_id=user_id[:128],
                account_id=account_id,
                email=email,
                is_active=True,
                chat_id=chat_id[:128],
                message_id=message_id[:128],
                correlation_id=correlation_id[:128],
                created_at=now,
                updated_at=now,
                superseded_at=None,
            )
        )


def _remove(user_id: str, account_id: str, email: str) -> int:
    account_id, email = _normalise(account_id, email)
    with db_session.session_scope() as session:
        return _deactivate(session, user_id, account_id, email)


async def add_email(
    user_id: str, account_id: str, email: str, *, chat_id: str, message_id: str, correlation_id: str
) -> None:
    """Store an additional address for the account. Raises on failure."""
    _require_enabled()
    await db_call("contact.add_email", _add, user_id, account_id, email, chat_id, message_id, correlation_id)


async def replace_email(
    user_id: str, account_id: str, email: str, *, chat_id: str, message_id: str, correlation_id: str
) -> None:
    """Make this the account's only active address, superseding whatever was there. Raises on failure."""
    _require_enabled()
    await db_call("contact.replace_email", _replace, user_id, account_id, email, chat_id, message_id, correlation_id)


async def remove_email(user_id: str, account_id: str, email: str) -> int:
    """Supersede one address. Returns how many rows it affected (0 when it was not on file). Raises on failure."""
    _require_enabled()
    return await db_call("contact.remove_email", _remove, user_id, account_id, email)
