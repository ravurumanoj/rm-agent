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
from app.schemas.orchestrator import ExtractedEntities, OrchestratorDecision
from app.services.contacts import (
    account_ids_in_scope,
    apply_mappings,
    conflict_question,
    missing_contact_question,
    resolve,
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
) -> tuple[OrchestratorDecision, dict[str, list[str]]]:
    """Store the mappings the RM gave and resolve the addresses this turn may search.

    Returns the decision to go on with and the resolved contacts. When an address the RM gave collides with one
    already stored, the decision is turned into a clarification that names both, so nothing is changed and no
    mailbox is searched until the RM says which is right. Everything else is applied and the mapping re-read, so
    the turn uses the addresses as they are after the update.
    """
    metadata = state.get("metadata") or {}
    user_id = str(metadata.get("user_id") or "")
    entities = decision.entities

    update = await apply_mappings(
        user_id,
        entities.contact_mappings,
        message=state.get("user_message", ""),
        chat_id=str(state.get("session_id") or ""),
        message_id=str((state.get("chat_context") or {}).get("user_message_id") or ""),
        correlation_id=get_correlation_id(),
    )

    if update.has_conflicts:
        logger.info(
            "[ORCH] contact_conflict accounts=%s; asking the RM before any mailbox is searched",
            [conflict.account_id for conflict in update.conflicts],
        )
        contacts = await resolve(user_id, account_ids_in_scope(entities))
        return _ask(decision, entities, conflict_question(update.conflicts)), contacts

    contacts = await resolve(user_id, account_ids_in_scope(decision.entities))
    if update.applied:
        logger.info("[ORCH] contacts_updated changes=%s", update.applied)

    missing = _missing_contacts(decision, contacts)
    if missing:
        logger.info("[ORCH] contact_missing accounts=%s; asking the RM before the agents run", missing)
        return _ask(decision, entities, missing_contact_question(missing)), contacts

    return decision, contacts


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


def _ask(decision: OrchestratorDecision, entities: ExtractedEntities, question: str) -> OrchestratorDecision:
    """Turn the decision into a question for the RM.

    Rebuilt rather than mutated: once validated, a decision means one thing, and this is a different one — ask,
    do not dispatch. The mappings are dropped with it, so the next turn reads them from the RM's answer rather
    than replaying the collision that caused the question.
    """
    return decision.model_copy(
        update={
            "intent": INTENT_NEEDS_CLARIFICATION,
            "clarification_question": question,
            "plan": None,
            "direct_reply": None,
            "entities": entities.model_copy(update={"contact_mappings": []}),
        }
    )


def make_orchestrator_node(agent: OrchestratorAgent) -> NodeFn:
    @traced_node(NODE_ORCHESTRATOR, describe=describe_routing)
    async def orchestrator_node(state: GraphState) -> dict[str, Any]:
        phase, decision = await agent.decide(state)
        # Store whatever account-to-email mappings the RM typed, then resolve the addresses this turn may use.
        # A collision with a stored address turns the turn into a question instead of a lookup, so no mailbox is
        # searched on a guess. Done before the decision is recorded and logged, so both show what actually ran.
        decision, contacts = await _apply_contacts(state, decision)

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
        if decision.intent == INTENT_DATA_REQUEST:
            update.update(plan=decision.plan, current_stage=0)
        if phase == PHASE_REPLAN:
            update["replan_count"] = state.get("replan_count", 0) + 1
        return update

    return orchestrator_node
