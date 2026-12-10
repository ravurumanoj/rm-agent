"""Nodes that reply to the RM without running agents: direct reply, safe decline, ask the RM.

All text comes from the orchestrator decision, which the LLM wrote for the current phase.

ask_human is the odd one out: it used to end the turn on the question and wait for the next message to carry
the answer. It now puts the question to the RM as a form card and waits inside the turn, so the answer comes
back as structured data and the work carries straight on. A card nobody answers no longer stops the turn: the
question's default is used when it has one, and without one the turn goes on with what it already knows. It
ends the turn the old way only when it has already asked all the rounds it may.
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


def _pending(state: GraphState, question: str, entities: ExtractedEntities) -> PendingClarification:
    """What the RM was asked and what was known when they were asked it, carried with the turn either way."""
    return PendingClarification(
        original_query=state.get("resolved_query") or state.get("user_message", ""),
        question=question,
        entities=entities,
    )


def _timed_out(state: GraphState, seconds: float) -> dict[str, Any]:
    """The node ran past its own limit, which happens only when the card's wait could not be excused.

    Carry on with what is known, exactly as an unanswered card does. Without a fallback this node has none, so
    the turn would stop on the timeout reply (app/graph/nodes/common.py) — and a question nobody answered is
    never a reason to end the turn.
    """
    question = tidy_markdown(state["decision"].clarification_question or "")
    entities = state.get("entities") or ExtractedEntities()
    logger.warning("[GRAPH] ask_human_timed_out limit_s=%.0f; continuing on what is known", seconds)
    return _carry_on(
        state, _pending(state, question, entities), HitlAnswer(question=question), _partial_scope(entities)
    )


@traced_node(NODE_ASK_HUMAN, on_timeout=_timed_out)
async def ask_human_node(state: GraphState) -> dict[str, Any]:
    """Put the orchestrator's question to the RM and, if it is answered, carry on in the same turn."""
    question = tidy_markdown(state["decision"].clarification_question or "")
    entities = state.get("entities") or ExtractedEntities()
    pending = _pending(state, question, entities)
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

    # Nobody answered, or the card was dismissed. Carry on with whatever is already known rather than losing
    # the turn: the orchestrator is told the question went unanswered, builds the best plan it can from what is
    # in hand, and the final answer says what it could not cover. An unanswered question is never a reason to
    # stop — the round guard above is what ends a turn that has asked all it may.
    logger.info(
        "[GRAPH] ask_human_unanswered source=%s; continuing on what is known (%s portfolio id(s))",
        answer.source, len(entities.portfolio_ids),
    )
    return _carry_on(state, pending, answer, _partial_scope(entities))
