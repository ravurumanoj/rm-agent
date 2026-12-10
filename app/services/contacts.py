"""Applies the account-to-email mappings the RM typed, and resolves the addresses a turn may search.

Three rules shape everything here, because the address decides whose mailbox is read:

1. An address is only ever accepted when it appears verbatim in the RM's own message, and only when it is
   actually an address. A value the model produced from anywhere else — the history, an earlier reply, its own
   guess — or that is not an address at all is dropped with a warning.
2. An `add` that collides with a different stored address is never applied on a guess. The RM is asked which one
   to use, with both values in the question, and settle_conflicts carries out what they answer.
3. That question is asked and answered inside the same turn. It cannot be left for a later pass: the answer
   ("use the new address") carries no address of its own, and rule 1 forbids taking one from anywhere but the
   message that proposed it.

`update` and `delete` are explicit instructions, so they are applied directly and the resolved mapping that the
turn goes on to use is re-read afterwards.

Never raises: when Postgres is unavailable the turn simply runs without stored contacts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.constants import CONTACT_INTENT_ADD, CONTACT_INTENT_DELETE, CONTACT_INTENT_UPDATE
from app.schemas.hitl import HitlAnswer, HitlRequest
from app.schemas.orchestrator import ClarificationForm, ContactMapping
from app.services import contact_store
from app.services.hitl import ask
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
    # Mappings that changed nothing: not verbatim in the message, not an address, or a removal of something that
    # was never on file.
    rejected: list[str] = field(default_factory=list)

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)


# Deliberately not RFC-complete: it only has to tell an address from something that is plainly not one (an
# account id, a name, a fragment of the sentence), because that value would otherwise be stored and then used to
# search a mailbox with.
_EMAIL = re.compile(r"^[^@\s<>,;:\"]+@[^@\s<>,;:\"]+\.[A-Za-z]{2,}$")
# What the model tends to carry along with an address it copied out of a sentence.
_EMAIL_WRAPPERS = " \t<>()[]{}\"'.,;:!?"


def clean_email(email: str) -> str:
    """The address as it should be stored: trimmed of the punctuation a sentence wraps it in, and lowercased.

    "<John.Doe@Acme.com>" and "john.doe@acme.com." both become "john.doe@acme.com", so the same address given
    two ways is one row, and a later remove matches what an earlier add stored.
    """
    return (email or "").strip().strip(_EMAIL_WRAPPERS).lower()


def looks_like_email(email: str) -> bool:
    """True when this is an address at all. Checked on the cleaned value, which is what would be stored."""
    return bool(_EMAIL.match(clean_email(email)))


def appears_verbatim(email: str, message: str) -> bool:
    """True when the address really is in the RM's message.

    Compared lowercased and as a substring, so "John.Doe@Acme.com." and "<john.doe@acme.com>" both match while
    an address the model altered or invented does not.
    """
    return bool(email) and clean_email(email) in (message or "").lower()


def account_ids_in_scope(entities) -> list[str]:
    """Accounts whose emails this turn may need: the portfolios the RM named, plus the client id when given."""
    ids = list(entities.portfolio_ids)
    if entities.client_id and entities.client_id not in ids:
        ids.append(entities.client_id)
    return ids


async def resolve(user_id: str, account_ids: list[str]) -> dict[str, list[str]]:
    """Active emails per account for this RM. Never raises: an unavailable store resolves to nothing."""
    if not (user_id and account_ids and contact_store.store_enabled()):
        logger.debug(
            "[CONTACTS] resolve_skipped has_user=%s accounts=%s store_enabled=%s; the turn runs without stored "
            "contacts", bool(user_id), len(account_ids), contact_store.store_enabled(),
        )
        return {}
    try:
        found = await contact_store.get_emails(user_id, account_ids)
        # Which accounts have an address on file decides whether a mailbox can be searched at all, so the gap
        # between what was asked for and what came back is worth having in the log.
        logger.debug(
            "[CONTACTS] resolved user_id=%s asked=%s with_email=%s without_email=%s",
            user_id, len(account_ids), sorted(found), sorted(set(account_ids) - set(found)),
        )
        return found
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
    # What each account holds as this message is worked through, not as it stood before it. One message can both
    # remove an address and give another ("drop old@x.com, use new@x.com"): read from the snapshot, the second
    # one would collide with an address the first already took away and the RM would be asked a question that
    # has no basis.
    current = {account: list(emails) for account, emails in existing.items()}

    for item in mappings:
        email = clean_email(item.email)
        if not appears_verbatim(item.email, message):
            update.rejected.append(f"{item.account_id} -> {item.email}")
            logger.warning(
                "[CONTACTS] rejected_not_verbatim user_id=%s account_id=%s email=%s; it is not in the RM's message",
                user_id, item.account_id, item.email,
            )
            continue
        if not looks_like_email(item.email):
            # It was in the message, but it is not an address: storing it would point a mailbox search at
            # nothing, and a later "remove it" would never match.
            update.rejected.append(f"{item.account_id} -> {item.email}")
            logger.warning(
                "[CONTACTS] rejected_not_an_email user_id=%s account_id=%s value=%s intent=%s",
                user_id, item.account_id, item.email, item.intent,
            )
            continue

        stored = current.get(item.account_id, [])
        try:
            if item.intent == CONTACT_INTENT_DELETE:
                removed = await contact_store.remove_email(user_id, item.account_id, email)
                if removed:
                    update.applied.append(f"removed {email} from {item.account_id}")
                    current[item.account_id] = [address for address in stored if address != email]
                else:
                    # Nothing was on file to remove, so nothing changed: saying it was removed would tell the RM
                    # their instruction took effect on an address this account never had.
                    update.rejected.append(f"{item.account_id} -> {email}")
                logger.info(
                    "[CONTACTS] removed user_id=%s account_id=%s email=%s rows=%s",
                    user_id, item.account_id, email, removed,
                )
            elif item.intent == CONTACT_INTENT_UPDATE:
                await contact_store.replace_email(
                    user_id, item.account_id, email,
                    chat_id=chat_id, message_id=message_id, correlation_id=correlation_id,
                )
                update.applied.append(f"{item.account_id} now uses {email}")
                current[item.account_id] = [email]
                logger.info(
                    "[CONTACTS] replaced user_id=%s account_id=%s email=%s superseded=%s",
                    user_id, item.account_id, email, stored,
                )
            elif stored and email not in stored:
                # An add that collides: do not guess which mailbox is the right one, ask the RM (settle_conflicts).
                update.conflicts.append(ContactConflict(item.account_id, list(stored), email))
                logger.info(
                    "[CONTACTS] conflict user_id=%s account_id=%s stored=%s proposed=%s; asking the RM",
                    user_id, item.account_id, stored, email,
                )
            else:
                await contact_store.add_email(
                    user_id, item.account_id, email,
                    chat_id=chat_id, message_id=message_id, correlation_id=correlation_id,
                )
                if email not in stored:
                    update.applied.append(f"{item.account_id} -> {email}")
                    current[item.account_id] = [*stored, email]
                logger.info(
                    "[CONTACTS] stored user_id=%s account_id=%s email=%s already_known=%s",
                    user_id, item.account_id, email, email in stored,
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


# Both questions above are choices, so they are offered as choices. The wording of each option is also what
# the RM's answer reads as afterwards, so it has to make sense on its own in the chat.
GO_ON_WITHOUT_EMAIL = "Go ahead without it"
SEND_EMAIL_ADDRESS = "I'll send you the address"
REPLACE_STORED_EMAIL = "Use the new address from now on"
KEEP_BOTH_EMAILS = "Keep both addresses"
NEW_EMAIL_IS_WRONG = "Ignore the new one, keep what you have"


def missing_contact_form() -> ClarificationForm:
    """Going on without an address is the safe default: the turn still answers from meetings and call records."""
    return ClarificationForm(
        options=[GO_ON_WITHOUT_EMAIL, SEND_EMAIL_ADDRESS],
        allow_text=True,
        default_option=GO_ON_WITHOUT_EMAIL,
    )


def conflict_form() -> ClarificationForm:
    """The three answers there are, and nothing else to type.

    No default: changing or keeping a stored address on a guess is not something to decide for the RM.
    No free text either, because settle_conflicts acts on the choice alone - a box whose contents are read by
    nothing would invite the RM to type an address that is then silently dropped. The question names both
    addresses, so each choice is unambiguous without one. An RM who meant a third address dismisses the card,
    which leaves the stored address untouched, and sends it in a message, where rule 1 can accept it.
    """
    return ClarificationForm(
        options=[REPLACE_STORED_EMAIL, KEEP_BOTH_EMAILS, NEW_EMAIL_IS_WRONG],
        allow_text=False,
        default_option="",
    )


# --- settling a collision with the RM -----------------------------------------------------------------------

# The three answers to the conflict question. Each is unique to that question, so an answer can be recognised by
# its choice alone, wherever it is found later in the turn.
CONFLICT_CHOICES = (REPLACE_STORED_EMAIL, KEEP_BOTH_EMAILS, NEW_EMAIL_IS_WRONG)


@dataclass
class ContactSettlement:
    """What the RM decided about a collision, and what was done about it."""

    answer: HitlAnswer
    applied: list[str] = field(default_factory=list)  # one readable line per change, as in ContactUpdate
    settled: bool = False  # the RM gave a usable answer; False means nothing was changed


def settled_conflict_answer(records: list[HitlAnswer] | None) -> HitlAnswer | None:
    """The conflict answer already given this turn, if any, so the same question is never put twice."""
    return next((record for record in reversed(records or []) if record.choice in CONFLICT_CHOICES), None)


async def settle_conflicts(
    user_id: str,
    conflicts: list[ContactConflict],
    *,
    chat_id: str,
    message_id: str,
    correlation_id: str,
) -> ContactSettlement:
    """Put the collision to the RM and carry out what they chose, before any mailbox is searched.

    Asked and applied here, in the same turn, and not left to a later pass: the answer ("use the new address
    from now on") carries no address of its own, and rule 1 at the top of this module forbids taking one from
    anywhere but the message that proposed it — so a later pass would have nothing it is allowed to act on and
    the RM's decision would quietly go nowhere.

    Never raises. Without a usable answer nothing is changed: the stored address stays, exactly as the question
    promised, and the turn goes on with it.
    """
    form = conflict_form()
    answer = await ask(
        HitlRequest.of(
            conflict_question(conflicts), form.options, allow_text=form.allow_text, default=form.default_option
        )
    )
    accounts = [conflict.account_id for conflict in conflicts]
    choice = answer.choice if answer.answered else ""
    settlement = ContactSettlement(answer=answer, settled=choice in CONFLICT_CHOICES)

    if choice == NEW_EMAIL_IS_WRONG:
        logger.info("[CONTACTS] conflict_dismissed accounts=%s; the stored address stays and is what the turn "
                    "searches", accounts)
        return settlement
    if choice not in (REPLACE_STORED_EMAIL, KEEP_BOTH_EMAILS):
        # No answer, dismissed, or free text nobody can act on safely. The proposed address is not stored and
        # the turn runs on what was already on file.
        logger.info(
            "[CONTACTS] conflict_unsettled accounts=%s source=%s choice=%s; nothing changed, the turn runs on the "
            "stored address", accounts, answer.source, choice or "-",
        )
        return settlement

    for conflict in conflicts:
        try:
            if choice == REPLACE_STORED_EMAIL:
                await contact_store.replace_email(
                    user_id, conflict.account_id, conflict.proposed,
                    chat_id=chat_id, message_id=message_id, correlation_id=correlation_id,
                )
                settlement.applied.append(f"{conflict.account_id} now uses {conflict.proposed}")
            else:
                await contact_store.add_email(
                    user_id, conflict.account_id, conflict.proposed,
                    chat_id=chat_id, message_id=message_id, correlation_id=correlation_id,
                )
                settlement.applied.append(f"{conflict.account_id} also uses {conflict.proposed}")
        except Exception as exc:
            logger.warning(
                "[CONTACTS] conflict_write_failed user_id=%s account_id=%s choice=%s error=%s: %s; the stored "
                "address stays", user_id, conflict.account_id, choice, type(exc).__name__, exc,
            )
    logger.info(
        "[CONTACTS] conflict_settled user_id=%s choice=%s accounts=%s applied=%s",
        user_id, choice, accounts, settlement.applied,
    )
    return settlement
