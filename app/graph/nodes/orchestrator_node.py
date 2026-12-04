"""Orchestrator node: runs the phase-adaptive decision and writes it into the state."""

from __future__ import annotations

from typing import Any

from app.agents.orchestrator.agent import OrchestratorAgent
from app.constants import (
    AGENT_CLIENT_INTERACTION,
    INTENT_DATA_REQUEST,
    INTENT_GREETING,
    INTENT_NEEDS_CLARIFICATION,
    INTENT_UNSAFE,
    NODE_ORCHESTRATOR,
    PHASE_REPLAN,
)
from app.graph.nodes.common import NodeFn, traced_node
from app.graph.state import GraphState
from app.graph.step_text import areas_phrase
from app.observability import get_correlation_id
from app.schemas.hitl import HitlAnswer
from app.schemas.orchestrator import ClarificationForm, ExtractedEntities, OrchestratorDecision
from app.services.contacts import (
    account_ids_in_scope,
    apply_mappings,
    missing_contact_form,
    missing_contact_question,
    resolve,
    settle_conflicts,
    settled_conflict_answer,
)
from app.utils.humanize import plural
from app.services.observability import record_routing_decision
from app.utils.logger import logger, preview


def describe_routing(update: dict[str, Any]) -> str:
    """Completed step: the decision taken, in the RM's terms. Which areas will be consulted, or why none will be."""
    decision = update["decision"]
    if decision.intent == INTENT_DATA_REQUEST and decision.plan:
        areas = areas_phrase(decision.plan.agents)
        if update.get("phase") == PHASE_REPLAN:
            return f"Worked out what was still missing, going back to {areas}"
        stages = len(decision.plan.stages)
        order = f", in {plural(stages, 'step')}" if stages > 1 else ""
        return f"Understood your question, I'll look into {areas}{order}"
    if decision.intent == INTENT_NEEDS_CLARIFICATION:
        return "I need one more detail from you before I can look this up"
    if decision.intent == INTENT_GREETING:
        return "Answered you directly, nothing to look up for this one"
    if decision.intent == INTENT_UNSAFE:
        return "This request can't be processed"
    return "This one is outside what I can help with"


async def _apply_contacts(
    state: GraphState, decision: OrchestratorDecision
) -> tuple[OrchestratorDecision, dict[str, list[str]], list[HitlAnswer]]:
    """Store the mappings the RM gave and resolve the addresses this turn may search.

    Returns the decision to go on with, the resolved contacts, and anything settled with the RM on the way (so
    the state records it and the answer can say what was used).

    A collision with a stored address is put to the RM here and carried out here, in this same pass. It is not
    turned into a clarification for a later pass to resolve: the RM's answer names no address, and an address
    may only ever be taken from the message that gave it, so a later pass would have nothing it could act on.
    Everything else is applied, then the mapping is re-read, so the turn runs on the addresses as they now are.
    """
    metadata = state.get("metadata") or {}
    user_id = str(metadata.get("user_id") or "")
    entities = decision.entities
    message_id = str((state.get("chat_context") or {}).get("user_message_id") or "")
    settled: list[HitlAnswer] = []

    update = await apply_mappings(
        user_id,
        entities.contact_mappings,
        message=state.get("user_message", ""),
        chat_id=str(state.get("session_id") or ""),
        message_id=message_id,
        correlation_id=get_correlation_id(),
    )

    if update.has_conflicts:
        accounts = [conflict.account_id for conflict in update.conflicts]
        # A replan or a second pass re-reads the same message, so the same collision comes back; the RM decided
        # it once and that decision stands for the turn.
        earlier = settled_conflict_answer(state.get("hitl_records"))
        if earlier is not None:
            logger.info(
                "[ORCH] contact_conflict_already_settled accounts=%s choice=%s; not asking again",
                accounts, earlier.choice,
            )
        else:
            logger.info("[ORCH] contact_conflict accounts=%s; asking the RM before any mailbox is searched", accounts)
            settlement = await settle_conflicts(
                user_id,
                update.conflicts,
                chat_id=str(state.get("session_id") or ""),
                message_id=message_id,
                correlation_id=get_correlation_id(),
            )
            settled.append(settlement.answer)
            if settlement.applied:
                logger.info("[ORCH] contacts_updated changes=%s", settlement.applied)

    # Read after the collision is settled, so the turn searches the address the RM confirmed and not the one it
    # would have used had they never been asked.
    contacts = await resolve(user_id, account_ids_in_scope(decision.entities))
    if update.applied:
        logger.info("[ORCH] contacts_updated changes=%s", update.applied)

    missing = _missing_contacts(decision, contacts)
    if missing:
        logger.info("[ORCH] contact_missing accounts=%s; asking the RM before the agents run", missing)
        return _ask(decision, entities, missing_contact_question(missing), missing_contact_form()), contacts, settled

    return decision, contacts, settled


def _missing_contacts(decision: OrchestratorDecision, contacts: dict[str, list[str]]) -> list[str]:
    """Accounts this turn needs an email for and has none, or [] when there is nothing worth asking about.

    Only asked when the turn is actually going to read client interactions: a plan without the client
    interaction agent never touches a mailbox, so a missing address is irrelevant to it. And never asked twice —
    once the RM has said to go on without an address, the turn proceeds on meetings and call records.
    """
    if decision.intent != INTENT_DATA_REQUEST or decision.plan is None:
        return []
    if AGENT_CLIENT_INTERACTION not in decision.plan.agents:
        return []
    if decision.entities.proceed_without_client_email:
        return []
    return [account for account in account_ids_in_scope(decision.entities) if not contacts.get(account)]


async def _contacts_in_scope(state: GraphState) -> dict[str, list[str]]:
    """Addresses on file for the accounts already known, for the prompt that is about to run.

    Known means: extracted on an earlier pass of this turn, or carried on the question the RM is answering.
    The opening message of a conversation has no account in scope yet, so there is nothing to look up.
    """
    pending = state.get("pending_clarification")
    entities = state.get("entities") or (pending.entities if pending else ExtractedEntities())
    accounts = account_ids_in_scope(entities)
    if not accounts:
        return state.get("client_contacts") or {}
    return await resolve(str((state.get("metadata") or {}).get("user_id") or ""), accounts)


def _ask(
    decision: OrchestratorDecision,
    entities: ExtractedEntities,
    question: str,
    form: ClarificationForm,
) -> OrchestratorDecision:
    """Turn the decision into a question for the RM, with the choices that answer it.

    Rebuilt rather than mutated: once validated, a decision means one thing, and this is a different one — ask,
    do not dispatch. The mappings are dropped with it: they have already been applied by the time this is
    reached, and carrying them would apply them a second time on the pass that handles the answer.
    """
    return decision.model_copy(
        update={
            "intent": INTENT_NEEDS_CLARIFICATION,
            "clarification_question": question,
            "clarification": form,
            "plan": None,
            "direct_reply": None,
            "entities": entities.model_copy(update={"contact_mappings": []}),
        }
    )


def make_orchestrator_node(agent: OrchestratorAgent) -> NodeFn:
    @traced_node(NODE_ORCHESTRATOR, describe=describe_routing)
    async def orchestrator_node(state: GraphState) -> dict[str, Any]:
        # Read the addresses on file for the accounts already in scope before deciding, not only after: a
        # message about an address the assistant is holding can then be recognised and answered, instead of
        # being read as a topic no agent covers and declined.
        state = {**state, "client_contacts": await _contacts_in_scope(state)}
        phase, decision = await agent.decide(state)
        # Store whatever account-to-email mappings the RM typed, then resolve the addresses this turn may use.
        # A collision with a stored address turns the turn into a question instead of a lookup, so no mailbox is
        # searched on a guess. Done before the decision is recorded and logged, so both show what actually ran.
        decision, contacts, settled = await _apply_contacts(state, decision)

        record_routing_decision(phase, decision)
        entities = decision.entities
        logger.info(
            "[ORCH] decision phase=%s intent=%s mode=%s agents=%s portfolio_ids=%s expected_count=%s client=%s "
            "contacts=%s resolved_query=%s reply=%s",
            phase, decision.intent, decision.plan.mode if decision.plan else "-",
            decision.plan.agents if decision.plan else [], entities.portfolio_ids,
            entities.expected_portfolio_count, entities.client_id or "-",
            {account: len(emails) for account, emails in contacts.items()} or "-",
            preview(decision.resolved_query),
            preview(decision.direct_reply or decision.clarification_question or ""),
        )

        update: dict[str, Any] = {
            "phase": phase,
            "decision": decision,
            "resolved_query": decision.resolved_query,
            # Replan and human-in-the-loop prompts do not see the history, so they keep the earlier summary.
            "conversation_summary": decision.conversation_summary or state.get("conversation_summary", ""),
            "entities": decision.entities,
            "client_contacts": contacts,
            "node_trace": [f"{NODE_ORCHESTRATOR}:{phase}:{decision.intent}"],
        }
        if settled:
            # Anything decided with the RM while the contacts were applied, kept in the state like every other
            # answer: later nodes read it, and the final answer can say which address it searched and why.
            update["hitl_records"] = settled
        if decision.intent == INTENT_DATA_REQUEST:
            update.update(plan=decision.plan, current_stage=0)
        if phase == PHASE_REPLAN:
            update["replan_count"] = state.get("replan_count", 0) + 1
        return update

    return orchestrator_node
