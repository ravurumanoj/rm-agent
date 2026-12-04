"""Conditional edges: the only place where graph routing decisions are made."""

from __future__ import annotations

from langgraph.graph import END
from langgraph.types import Send

from app.config import settings
from app.constants import (
    AGENT_TO_NODE,
    HITL_MAX_ROUNDS_PER_TURN,
    INTENT_DATA_REQUEST,
    INTENT_GREETING,
    INTENT_NEEDS_CLARIFICATION,
    INTENT_OUT_OF_SCOPE,
    INTENT_UNSAFE,
    NODE_ADMIN_DIRECT,
    NODE_ASK_HUMAN,
    NODE_DIRECT_REPLY,
    NODE_FINAL_AGENT,
    NODE_ORCHESTRATOR,
    NODE_REDUCE_OUTPUTS,
    NODE_SAFE_DECLINE,
    NODE_STAGE_DISPATCH,
    VERDICT_ASK_HUMAN,
    VERDICT_REPLAN,
)
from app.graph.direct_answer import is_admin_direct_ready
from app.graph.state import GraphState
from app.graph.tasks import build_stage_tasks
from app.utils.logger import logger

_INTENT_TO_NODE = {
    INTENT_DATA_REQUEST: NODE_STAGE_DISPATCH,
    INTENT_GREETING: NODE_DIRECT_REPLY,
    INTENT_NEEDS_CLARIFICATION: NODE_ASK_HUMAN,
    INTENT_OUT_OF_SCOPE: NODE_SAFE_DECLINE,
    INTENT_UNSAFE: NODE_SAFE_DECLINE,
}


# The next_after_* helpers below hold the routing rules and nothing else: no logging and no side effects, so
# app/graph/resume.py can ask "where would this state have gone next?" without the decision being taken twice or
# logged twice. The route_after_* edges are these helpers plus the log line LangGraph's routing writes.


def next_after_orchestrator(state: GraphState) -> str:
    """Node the orchestrator's decision routes to; an unknown intent declines safely."""
    return _INTENT_TO_NODE.get(state["decision"].intent) or NODE_SAFE_DECLINE


def next_after_stage_join(state: GraphState) -> str:
    """The next stage while one remains, otherwise on to consolidating the evidence.

    The one exception is a turn planned for the administrative agent alone that came back with its answer: that
    answer is already written and cited, so it is delivered as it stands and the rest of the tail is skipped
    (ADMIN_DIRECT_ANSWER; the conditions are in app/graph/direct_answer.py).
    """
    completed, total = state.get("current_stage", 0), len(state["plan"].stages)
    if completed < total:
        return NODE_STAGE_DISPATCH
    return NODE_ADMIN_DIRECT if is_admin_direct_ready(state) else NODE_REDUCE_OUTPUTS


def next_after_ask_human(state: GraphState) -> str:
    """Back to the orchestrator with the RM's answer, or out when the question became the reply instead."""
    return END if state.get("final_output") else NODE_ORCHESTRATOR


def next_after_sufficiency(state: GraphState) -> str:
    """Back to the orchestrator while the budget allows, otherwise on to the answer.

    Asking the RM is budgeted like a replan: each round of questions costs a trip through the orchestrator and
    the agents, and a turn that keeps asking never gets to an answer.
    """
    verdict = state["sufficiency"].verdict
    replan_allowed = state.get("replan_count", 0) < settings.AGENT_MAX_REPLAN_LOOPS
    ask_allowed = state.get("hitl_rounds", 0) < HITL_MAX_ROUNDS_PER_TURN
    loop_back = (verdict == VERDICT_ASK_HUMAN and ask_allowed) or (verdict == VERDICT_REPLAN and replan_allowed)
    return NODE_ORCHESTRATOR if loop_back else NODE_FINAL_AGENT


def next_after_release_gate(state: GraphState) -> str:
    """Where the gate sends the turn, read from the state the gate has just updated.

    Back to the orchestrator on a verdict that loops back (the draft was discarded), straight to the end when the
    gate promoted the draft to final_output, and on to the final agent when there was no usable draft to promote.
    """
    if next_after_sufficiency(state) == NODE_ORCHESTRATOR:
        return NODE_ORCHESTRATOR
    return END if state.get("final_output") else NODE_FINAL_AGENT


def route_after_orchestrator(state: GraphState) -> str:
    intent = state["decision"].intent
    next_node = next_after_orchestrator(state)
    if _INTENT_TO_NODE.get(intent) is None:
        logger.warning("[GRAPH] route from=orchestrator unknown_intent=%s next=%s (safe default)", intent, next_node)
        return next_node
    logger.info("[GRAPH] route from=orchestrator intent=%s next=%s", intent, next_node)
    return next_node


def route_after_ask_human(state: GraphState) -> str:
    next_node = next_after_ask_human(state)
    logger.info(
        "[GRAPH] route from=ask_human rounds=%s answered=%s next=%s",
        state.get("hitl_rounds", 0), not state.get("final_output"), next_node,
    )
    return next_node


def fan_out_stage(state: GraphState) -> list[Send]:
    """One Send per step of the current stage; steps in a stage run concurrently."""
    tasks = build_stage_tasks(state)
    logger.info(
        "[GRAPH] fan_out stage=%s/%s agents=%s attempt=%s",
        state.get("current_stage", 0) + 1, len(state["plan"].stages), [task.agent for task in tasks],
        tasks[0].attempt if tasks else "-",
    )
    return [Send(AGENT_TO_NODE[task.agent], {"task": task}) for task in tasks]


def route_after_stage_join(state: GraphState) -> str:
    completed, total = state.get("current_stage", 0), len(state["plan"].stages)
    next_node = next_after_stage_join(state)
    logger.info("[GRAPH] route from=stage_join stages_done=%s/%s next=%s", completed, total, next_node)
    return next_node


def route_after_release_gate(state: GraphState) -> str:
    next_node = next_after_release_gate(state)
    logger.info(
        "[GRAPH] route from=release_gate verdict=%s released=%s next=%s",
        getattr(state.get("sufficiency"), "verdict", "-"), bool(state.get("final_output")), next_node,
    )
    return next_node


def route_after_sufficiency(state: GraphState) -> str:
    """Loop back for a replan only while budget remains; the final agent discloses what is still missing."""
    verdict = state["sufficiency"].verdict
    replan_count = state.get("replan_count", 0)
    replan_allowed = replan_count < settings.AGENT_MAX_REPLAN_LOOPS
    next_node = next_after_sufficiency(state)
    if verdict == VERDICT_REPLAN and not replan_allowed:
        logger.warning(
            "[GRAPH] route from=sufficiency verdict=%s replans=%s/%s next=%s (replan budget exhausted; answering with gaps)",
            verdict, replan_count, settings.AGENT_MAX_REPLAN_LOOPS, next_node,
        )
    else:
        logger.info(
            "[GRAPH] route from=sufficiency verdict=%s replans=%s/%s next=%s",
            verdict, replan_count, settings.AGENT_MAX_REPLAN_LOOPS, next_node,
        )
    return next_node
