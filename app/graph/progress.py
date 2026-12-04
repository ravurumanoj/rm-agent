"""What each node of the turn costs, so progress can be shown as a percentage.

The weights are relative, not seconds: they say an agent run costs about five times an orchestrator decision.
Only their ratios matter, and the bar stays honest as long as those ratios are roughly right. Nodes that only
do bookkeeping (stage dispatch and join, the terminal replies) weigh nothing and move the bar not at all.
"""

from __future__ import annotations

from typing import Any

from app.constants import (
    AGENT_TO_NODE,
    NODE_ADMIN_AGENT,
    NODE_ADMIN_DIRECT,
    NODE_ASK_HUMAN,
    NODE_CLIENT_INTERACTION_AGENT,
    NODE_FINAL_AGENT,
    NODE_FINAL_DRAFT,
    NODE_ORCHESTRATOR,
    NODE_PORTFOLIO_AGENT,
    NODE_REDUCE_OUTPUTS,
    NODE_RELEASE_GATE,
    NODE_SUFFICIENCY,
    VERDICT_ASK_HUMAN,
    VERDICT_REPLAN,
)
from app.graph.direct_answer import is_admin_direct_plan
from app.schemas.orchestrator import ExecutionPlan

AGENT_WEIGHT = 5.0  # a reasoning loop with tool calls: by far the slowest part of a turn

NODE_WEIGHTS: dict[str, float] = {
    NODE_ORCHESTRATOR: 1.0,
    NODE_PORTFOLIO_AGENT: AGENT_WEIGHT,
    NODE_CLIENT_INTERACTION_AGENT: AGENT_WEIGHT,
    NODE_ADMIN_AGENT: AGENT_WEIGHT,
    NODE_REDUCE_OUTPUTS: 2.0,  # map-reduce may run several LLM calls here
    NODE_SUFFICIENCY: 1.0,
    NODE_FINAL_AGENT: 3.0,
    # Running in parallel, the answer is written in final_draft and release_gate only decides its fate, so the
    # weight of writing it sits on the draft and the gate itself is worth nothing. turn_total still counts one
    # answer (NODE_FINAL_AGENT, same weight), which is what a released draft costs.
    NODE_FINAL_DRAFT: 3.0,
    NODE_RELEASE_GATE: 0.0,
    # Handing over an answer that is already written: text assembly, no model call. Worth something rather than
    # nothing, so the bar moves on the last step of a fast-path turn instead of jumping at the close.
    NODE_ADMIN_DIRECT: 1.0,
    # Putting a question to the RM is not work: the bar must not creep while the turn is waiting on them.
    NODE_ASK_HUMAN: 0.0,
}

# What a turn is assumed to cost before the orchestrator has said what it involves: the smallest turn that
# actually looks something up - one agent, the review and check that follow it, then the answer.
# Counting only the orchestrator would be exact and useless: the moment it finished, done would equal total and
# the bar would read 99% - and stay there for the whole of a turn that stopped to ask the RM a question, since
# the percentage is a high-water mark. A provisional total that is too large only makes the bar cautious, which
# is the right way round, and the orchestrator's decision replaces it with the real one a moment later.
INITIAL_TOTAL = (
    NODE_WEIGHTS[NODE_ORCHESTRATOR]
    + AGENT_WEIGHT
    + NODE_WEIGHTS[NODE_REDUCE_OUTPUTS]
    + NODE_WEIGHTS[NODE_SUFFICIENCY]
    + NODE_WEIGHTS[NODE_FINAL_AGENT]
)

# Short titles for the bar. The step labels are written for the steps list and are too long to sit next to it.
PROGRESS_TITLES: dict[str, str] = {
    NODE_ORCHESTRATOR: "Reading your question",
    NODE_PORTFOLIO_AGENT: "Looking up portfolio data",
    NODE_CLIENT_INTERACTION_AGENT: "Looking up client interactions",
    NODE_ADMIN_AGENT: "Searching the firm's policies",
    NODE_REDUCE_OUTPUTS: "Reviewing what came back",
    NODE_SUFFICIENCY: "Checking the answer covers your question",
    NODE_FINAL_AGENT: "Writing your response",
    NODE_ADMIN_DIRECT: "Writing your response",
    NODE_ASK_HUMAN: "Waiting for your answer",
}
REPLAN_TITLE = "Working out what is still missing"
DONE_TITLE = "Your response is ready"


def node_weight(node: str) -> float:
    """What this node is worth; 0 for nodes that only do bookkeeping."""
    return NODE_WEIGHTS.get(node, 0.0)


def round_weight(plan: ExecutionPlan) -> float:
    """One retrieval round: every agent in the plan, then the review and the check of what they returned."""
    agents = sum(node_weight(AGENT_TO_NODE.get(agent, "")) for agent in plan.agents)
    return agents + node_weight(NODE_REDUCE_OUTPUTS) + node_weight(NODE_SUFFICIENCY)


def turn_total(plan: ExecutionPlan) -> float:
    """What a decision commits the turn to: the decision itself, one retrieval round, then writing the answer.

    Read from an orchestrator pass that has not been counted yet, so it covers that pass as well as the work it
    leads to. That makes it the right measure for every pass - the first decision, a re-plan, or the one that
    follows an answer from the RM (app/services/unique_progress.py).

    A plan answered directly commits to far less: that agent, then handing its answer over. There is no
    review, no check and no answer to write (ADMIN_DIRECT_ANSWER).
    """
    if is_admin_direct_plan(plan):
        return node_weight(NODE_ORCHESTRATOR) + node_weight(NODE_ADMIN_AGENT) + node_weight(NODE_ADMIN_DIRECT)
    return node_weight(NODE_ORCHESTRATOR) + round_weight(plan) + node_weight(NODE_FINAL_AGENT)


def progress_title(node: str, state: Any) -> str:
    """Title to show while this node runs; empty means leave the current title alone."""
    if node == NODE_ORCHESTRATOR and isinstance(state, dict):
        verdict = state.get("sufficiency")
        # The orchestrator runs again after the check asked for more: say that, not "reading your question".
        if verdict is not None and verdict.verdict in (VERDICT_REPLAN, VERDICT_ASK_HUMAN):
            return REPLAN_TITLE
    return PROGRESS_TITLES.get(node, "")
