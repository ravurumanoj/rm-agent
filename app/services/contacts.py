"""Applies the account-to-email mappings the RM typed, and resolves the addresses a turn may search.

Two rules shape everything here, because the address decides whose mailbox is read:

1. An address is only ever accepted when it appears verbatim in the RM's own message. A value the model
   produced from anywhere else — the history, an earlier reply, its own guess — is dropped with a warning.
2. An `add` that collides with a different stored address is never applied. The RM is asked which one to use,
   with both values in the question, and the stored mapping stays untouched until they answer.

`update` and `delete` are explicit instructions, so they are applied directly and the resolved mapping that the
turn goes on to use is re-read afterwards.

Never raises: when Postgres is unavailable the turn simply runs without stored contacts.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.constants import CONTACT_INTENT_ADD, CONTACT_INTENT_DELETE, CONTACT_INTENT_UPDATE
from app.schemas.orchestrator import ContactMapping
from app.services import contact_store
from app.utils.logger import logger


@dataclass(frozen=True)
class ContactConflict:
    """The RM gave an address for an account that already has a different one stored."""

    account_id: str
    existing: list[str]
    proposed: str


@dataclass
class ContactUpdate:
    """What applying this turn's mappings did."""

    applied: list[str] = field(default_factory=list)  # one readable line per change, for the log and the reply
    conflicts: list[ContactConflict] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)  # failed the verbatim check

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


def appears_verbatim(email: str, message: str) -> bool:
    """True when the address really is in the RM's message.

    Compared lowercased and as a substring, so "John.Doe@Acme.com." and "<john.doe@acme.com>" both match while
    an address the model altered or invented does not.
    """
    return bool(email) and email.strip().lower() in (message or "").lower()


def account_ids_in_scope(entities) -> list[str]:
    """Accounts whose emails this turn may need: the portfolios the RM named, plus the client id when given."""
    ids = list(entities.portfolio_ids)
    if entities.client_id and entities.client_id not in ids:
        ids.append(entities.client_id)
    return ids


async def resolve(user_id: str, account_ids: list[str]) -> dict[str, list[str]]:
    """Active emails per account for this RM. Never raises: an unavailable store resolves to nothing."""
    if not (user_id and account_ids and contact_store.store_enabled()):
        return {}
    try:
        return await contact_store.get_emails(user_id, account_ids)
    except Exception as exc:
        logger.warning(
            "[CONTACTS] resolve_failed user_id=%s accounts=%s error=%s: %s; the turn runs without stored contacts",
            user_id, account_ids, type(exc).__name__, exc,
        )
        return {}


async def apply_mappings(
    user_id: str,
    mappings: list[ContactMapping],
    *,
    message: str,
    chat_id: str,
    message_id: str,
    correlation_id: str,
) -> ContactUpdate:
    """Apply what the RM asked for. Never raises; a failure on one mapping does not stop the others."""
    update = ContactUpdate()
    if not mappings:
        return update
    if not user_id:
        logger.warning("[CONTACTS] skipped reason=no_user_id count=%s; mappings are owned by an RM", len(mappings))
        return update
    if not contact_store.store_enabled():
        logger.info("[CONTACTS] store_disabled count=%s; the mappings the RM gave are not stored", len(mappings))
        return update

    existing = await resolve(user_id, [item.account_id for item in mappings])

    for item in mappings:
        if not appears_verbatim(item.email, message):
            update.rejected.append(f"{item.account_id} -> {item.email}")
            logger.warning(
                "[CONTACTS] rejected_not_verbatim user_id=%s account_id=%s email=%s; it is not in the RM's message",
                user_id, item.account_id, item.email,
            )
            continue

        stored = existing.get(item.account_id, [])
        try:
            if item.intent == CONTACT_INTENT_DELETE:
                removed = await contact_store.remove_email(user_id, item.account_id, item.email)
                update.applied.append(f"removed {item.email} from {item.account_id}")
                logger.info(
                    "[CONTACTS] removed user_id=%s account_id=%s email=%s rows=%s",
                    user_id, item.account_id, item.email, removed,
                )
            elif item.intent == CONTACT_INTENT_UPDATE:
                await contact_store.replace_email(
                    user_id, item.account_id, item.email,
                    chat_id=chat_id, message_id=message_id, correlation_id=correlation_id,
                )
                update.applied.append(f"{item.account_id} now uses {item.email}")
                logger.info(
                    "[CONTACTS] replaced user_id=%s account_id=%s email=%s superseded=%s",
                    user_id, item.account_id, item.email, stored,
                )
            elif stored and item.email not in stored:
                # An add that collides: do not guess which mailbox is the right one, ask the RM.
                update.conflicts.append(ContactConflict(item.account_id, list(stored), item.email))
                logger.info(
                    "[CONTACTS] conflict user_id=%s account_id=%s stored=%s proposed=%s; asking the RM",
                    user_id, item.account_id, stored, item.email,
                )
            else:
                await contact_store.add_email(
                    user_id, item.account_id, item.email,
                    chat_id=chat_id, message_id=message_id, correlation_id=correlation_id,
                )
                if item.email not in stored:
                    update.applied.append(f"{item.account_id} -> {item.email}")
                logger.info(
                    "[CONTACTS] stored user_id=%s account_id=%s email=%s already_known=%s",
                    user_id, item.account_id, item.email, item.email in stored,
                )
        except Exception as exc:
            logger.warning(
                "[CONTACTS] write_failed user_id=%s account_id=%s intent=%s error=%s: %s; the turn goes on",
                user_id, item.account_id, item.intent, type(exc).__name__, exc,
            )
    return update


def missing_contact_question(accounts: list[str]) -> str:
    """The question put to the RM when email is needed for an account that has no address on file.

    Self-contained for the same reason as the conflict question: the next turn may be handled by an instance
    that was never told anything, and the chat history has to carry the whole exchange.
    """
    listed = ", ".join(accounts)
    noun = "these accounts" if len(accounts) > 1 else "this account"
    address = "the address for each" if len(accounts) > 1 else "the address"
    return (
        f"I don't have a client email address on file for {noun}: {listed}.\n\n"
        f"I need one before I can search any email. Could you share {address}? Or, if you prefer, tell me to go "
        "ahead without it and I'll answer from meetings and call records only."
    )


def conflict_question(conflicts: list[ContactConflict]) -> str:
    """The question put to the RM when an address collides with a stored one.

    Written to stand on its own, naming both addresses, so the next turn can be understood from the chat history
    alone and does not depend on anything this instance happens to hold in memory.
    """
    lines = []
    for conflict in conflicts:
        stored = " and ".join(conflict.existing)
        lines.append(
            f"- Account {conflict.account_id}: I already have {stored} on file, and your message gives "
            f"{conflict.proposed}."
        )
    body = "\n".join(lines)
    plural = "these accounts" if len(conflicts) > 1 else "this account"
    return (
        f"Before I search any mailbox, I need to be sure which address to use for {plural}:\n\n{body}\n\n"
        "Shall I replace the stored address with the new one, keep both, or is one of them wrong? "
        "Nothing has been changed yet."
    )
