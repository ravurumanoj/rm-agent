"""Nodes that reply to the RM without running agents: direct reply, safe decline, ask the RM.

All text comes from the orchestrator decision, which the LLM wrote for the current phase.

ask_human is the odd one out: it used to end the turn on the question and wait for the next message to carry
the answer. It now puts the question to the RM as a form card and waits inside the turn, so the answer comes
back as structured data and the work carries straight on. It still ends the turn the old way whenever the card
cannot be answered — nobody replies, the RM dismisses it, or the turn has already asked enough.
"""

from __future__ import annotations

from typing import Any

from app.constants import (
    HITL_MAX_ROUNDS_PER_TURN,
    NODE_ASK_HUMAN,
    NODE_DIRECT_REPLY,
    NODE_SAFE_DECLINE,
    OUTCOME_CLARIFICATION,
    OUTCOME_DECLINED,
    OUTCOME_GREETING,
)
from app.graph.nodes.common import traced_node
from app.graph.state import GraphState
from app.schemas.hitl import HitlAnswer, HitlRequest
from app.schemas.orchestrator import ExtractedEntities, PendingClarification
from app.services.hitl import ask
from app.utils.logger import logger, preview
from app.utils.markdown import tidy_markdown


def _reply(state: GraphState, node: str, outcome: str) -> dict[str, Any]:
    # Tidied like the final answer, so everything the RM reads has its spacing normalised the same way.
    reply = tidy_markdown(state["decision"].direct_reply or "")
    logger.info("[GRAPH] terminal_reply node=%s outcome=%s reply=%s", node, outcome, preview(reply))
    return {"final_output": reply, "citations": [], "outcome": outcome, "node_trace": [node]}


@traced_node(NODE_DIRECT_REPLY)
async def direct_reply_node(state: GraphState) -> dict[str, Any]:
    return _reply(state, NODE_DIRECT_REPLY, OUTCOME_GREETING)


@traced_node(NODE_SAFE_DECLINE)
async def safe_decline_node(state: GraphState) -> dict[str, Any]:
    return _reply(state, NODE_SAFE_DECLINE, OUTCOME_DECLINED)


def _build_request(state: GraphState, question: str) -> HitlRequest:
    """The question as a card: the choices the orchestrator listed, or a plain text box when it listed none."""
    clarification = state["decision"].clarification
    if clarification is None:
        return HitlRequest.of(question)
    return HitlRequest.of(
        question,
        clarification.options,
        allow_text=clarification.allow_text,
        default=clarification.default_option,
    )


def _end_turn(question: str, pending: PendingClarification, answer: HitlAnswer | None) -> dict[str, Any]:
    """Ask the old way: the question becomes the reply and the next message is treated as its answer."""
    return {
        "final_output": question,
        "citations": [],
        "outcome": OUTCOME_CLARIFICATION,
        "new_pending_clarification": pending,
        "hitl_records": [answer] if answer is not None else [],
        "node_trace": [NODE_ASK_HUMAN],
    }


def _carry_on(
    state: GraphState, pending: PendingClarification, answer: HitlAnswer, entities: ExtractedEntities
) -> dict[str, Any]:
    """Hand the answer back to the orchestrator, which re-reads the request with it in hand.

    The sufficiency verdict is cleared because it has now been acted on: left in place it would send the
    orchestrator straight back into the human-in-the-loop phase and ask the same question again.
    """
    return {
        "pending_clarification": pending,
        "entities": entities,
        "sufficiency": None,
        "hitl_records": [answer],
        "hitl_rounds": state.get("hitl_rounds", 0) + 1,
        "node_trace": [NODE_ASK_HUMAN],
    }


def _partial_scope(entities: ExtractedEntities) -> ExtractedEntities:
    """Shrink the stated portfolio count to the IDs actually in hand, so the turn can run on what it has.

    Without this the decision cannot validate: a request for four portfolios holding two IDs is rejected, which
    is right while there is still someone to ask and wrong once nobody has answered.
    """
    return entities.model_copy(
        update={"expected_portfolio_count": len(entities.portfolio_ids), "proceed_with_partial_scope": True}
    )


@traced_node(NODE_ASK_HUMAN)
async def ask_human_node(state: GraphState) -> dict[str, Any]:
    """Put the orchestrator's question to the RM and, if it is answered, carry on in the same turn."""
    question = tidy_markdown(state["decision"].clarification_question or "")
    entities = state.get("entities") or ExtractedEntities()
    pending = PendingClarification(
        original_query=state.get("resolved_query") or state.get("user_message", ""),
        question=question,
        entities=entities,
    )
    rounds = state.get("hitl_rounds", 0)
    logger.info(
        "[GRAPH] ask_human phase=%s round=%s known_portfolio_ids=%s expected_count=%s question=%s",
        state.get("phase", ""), rounds + 1, entities.portfolio_ids, entities.expected_portfolio_count,
        preview(question),
    )

    if rounds >= HITL_MAX_ROUNDS_PER_TURN:
        logger.info("[GRAPH] ask_human_rounds_spent rounds=%s; ending the turn on the question", rounds)
        return _end_turn(question, pending, None)

    answer = await ask(_build_request(state, question))
    if answer.answered:
        return _carry_on(state, pending, answer, entities)

    # Nobody answered. Carry on with the portfolios already named rather than losing the turn; the final
    # answer says what it could not cover. With nothing named there is nothing to carry on with, so the
    # question becomes the reply and the RM answers it whenever they come back.
    if entities.portfolio_ids:
        logger.info("[GRAPH] ask_human_unanswered source=%s; continuing on %s portfolio(s)",
                    answer.source, len(entities.portfolio_ids))
        return _carry_on(state, pending, answer, _partial_scope(entities))

    logger.info("[GRAPH] ask_human_unanswered source=%s; nothing to continue on, ending the turn", answer.source)
    return _end_turn(question, pending, answer)
