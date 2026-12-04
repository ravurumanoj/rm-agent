"""Assembles the multi-agent workflow graph.

START -> orchestrator -> {direct_reply | safe_decline | ask_human | stage_dispatch}
ask_human -> orchestrator (the RM answered the card) | END (nobody did, so the question is the reply)
stage_dispatch -> (fan-out) {portfolio_agent | client_interaction_agent | admin_agent} -> stage_join
stage_join -> stage_dispatch (next stage) | reduce_outputs -> sufficiency_check
sufficiency_check -> orchestrator (replan / ask human) | final_agent -> END

With ADMIN_DIRECT_ANSWER on, a turn planned for the administrative agent alone that came back with its answer
leaves the tail out altogether: stage_join -> admin_direct -> END. Every other turn, and that one when its
answer did not arrive, takes the route above unchanged (app/graph/direct_answer.py).

With PARALLEL_SUFFICIENCY_AND_FINAL on, the tail of the graph runs the check and the answer at the same time:
reduce_outputs -> (fan-out) {sufficiency_check | final_draft} -> release_gate
release_gate -> orchestrator (replan / ask human, draft discarded) | END (draft released) | final_agent (no draft)
"""

from __future__ import annotations

from functools import lru_cache

from langgraph.graph import END, START, StateGraph

from app.constants import (
    AGENT_TO_NODE,
    NODE_ADMIN_AGENT,
    NODE_ADMIN_DIRECT,
    NODE_ASK_HUMAN,
    NODE_CLIENT_INTERACTION_AGENT,
    NODE_DIRECT_REPLY,
    NODE_FINAL_AGENT,
    NODE_FINAL_DRAFT,
    NODE_ORCHESTRATOR,
    NODE_PORTFOLIO_AGENT,
    NODE_REDUCE_OUTPUTS,
    NODE_RELEASE_GATE,
    NODE_SAFE_DECLINE,
    NODE_STAGE_DISPATCH,
    NODE_STAGE_JOIN,
    NODE_SUFFICIENCY,
    PARALLEL_SUFFICIENCY_AND_FINAL,
)
from app.graph.dependencies import GraphDependencies
from app.graph.edges import (
    fan_out_stage,
    route_after_ask_human,
    route_after_orchestrator,
    route_after_release_gate,
    route_after_stage_join,
    route_after_sufficiency,
)
from app.graph.resume import ENTRY_NODES, route_entry
from app.graph.nodes.answer_nodes import (
    admin_direct_node,
    make_final_draft_node,
    make_final_node,
    make_sufficiency_node,
    reduce_outputs_node,
    release_gate_node,
)
from app.graph.nodes.execution_nodes import make_agent_node, stage_dispatch_node, stage_join_node
from app.graph.nodes.orchestrator_node import make_orchestrator_node
from app.graph.nodes.terminal_nodes import ask_human_node, direct_reply_node, safe_decline_node
from app.graph.state import AgentNodeInput, GraphState

AGENT_NODES = tuple(AGENT_TO_NODE.values())


def build_graph(deps: GraphDependencies | None = None):
    deps = deps or GraphDependencies()
    graph = StateGraph(GraphState)

    graph.add_node(NODE_ORCHESTRATOR, make_orchestrator_node(deps.orchestrator))
    graph.add_node(NODE_DIRECT_REPLY, direct_reply_node)
    graph.add_node(NODE_SAFE_DECLINE, safe_decline_node)
    graph.add_node(NODE_ASK_HUMAN, ask_human_node)
    graph.add_node(NODE_STAGE_DISPATCH, stage_dispatch_node)
    graph.add_node(NODE_PORTFOLIO_AGENT, make_agent_node(deps.portfolio, NODE_PORTFOLIO_AGENT), input_schema=AgentNodeInput)
    graph.add_node(
        NODE_CLIENT_INTERACTION_AGENT,
        make_agent_node(deps.client_interaction, NODE_CLIENT_INTERACTION_AGENT),
        input_schema=AgentNodeInput,
    )
    graph.add_node(NODE_ADMIN_AGENT, make_agent_node(deps.admin, NODE_ADMIN_AGENT), input_schema=AgentNodeInput)
    graph.add_node(NODE_STAGE_JOIN, stage_join_node)
    graph.add_node(NODE_REDUCE_OUTPUTS, reduce_outputs_node)
    graph.add_node(NODE_SUFFICIENCY, make_sufficiency_node(deps.sufficiency))
    graph.add_node(NODE_FINAL_AGENT, make_final_node(deps.final))
    # Built in whatever ADMIN_DIRECT_ANSWER says, so only the routing into it is switched: a turn checkpointed
    # by a build that had it on can still be resumed by one that has it off, and vice versa.
    graph.add_node(NODE_ADMIN_DIRECT, admin_direct_node)

    # A normal turn enters at the orchestrator; a turn restored from a checkpoint re-enters at the node it had
    # reached, so the stages it already completed are not run again (see app/graph/resume.py).
    graph.add_conditional_edges(START, route_entry, list(ENTRY_NODES))
    graph.add_conditional_edges(
        NODE_ORCHESTRATOR,
        route_after_orchestrator,
        [NODE_DIRECT_REPLY, NODE_SAFE_DECLINE, NODE_ASK_HUMAN, NODE_STAGE_DISPATCH],
    )
    graph.add_conditional_edges(NODE_STAGE_DISPATCH, fan_out_stage, list(AGENT_NODES))
    for agent_node in AGENT_NODES:
        graph.add_edge(agent_node, NODE_STAGE_JOIN)
    graph.add_conditional_edges(
        NODE_STAGE_JOIN, route_after_stage_join, [NODE_STAGE_DISPATCH, NODE_REDUCE_OUTPUTS, NODE_ADMIN_DIRECT]
    )
    if PARALLEL_SUFFICIENCY_AND_FINAL:
        # Two plain edges out of reduce_outputs: LangGraph runs both nodes in the same super-step, and
        # release_gate, having an edge from each, runs once both have finished.
        graph.add_node(NODE_FINAL_DRAFT, make_final_draft_node(deps.final))
        graph.add_node(NODE_RELEASE_GATE, release_gate_node)
        graph.add_edge(NODE_REDUCE_OUTPUTS, NODE_SUFFICIENCY)
        graph.add_edge(NODE_REDUCE_OUTPUTS, NODE_FINAL_DRAFT)
        graph.add_edge(NODE_SUFFICIENCY, NODE_RELEASE_GATE)
        graph.add_edge(NODE_FINAL_DRAFT, NODE_RELEASE_GATE)
        graph.add_conditional_edges(
            NODE_RELEASE_GATE, route_after_release_gate, [NODE_ORCHESTRATOR, NODE_FINAL_AGENT, END]
        )
    else:
        graph.add_edge(NODE_REDUCE_OUTPUTS, NODE_SUFFICIENCY)
        graph.add_conditional_edges(NODE_SUFFICIENCY, route_after_sufficiency, [NODE_ORCHESTRATOR, NODE_FINAL_AGENT])

    # ask_human is no longer terminal: a question the RM answers inside the turn goes back to the orchestrator,
    # which re-reads the request with the answer in hand. It still ends the turn when nobody answers.
    graph.add_conditional_edges(NODE_ASK_HUMAN, route_after_ask_human, [NODE_ORCHESTRATOR, END])

    for terminal in (NODE_DIRECT_REPLY, NODE_SAFE_DECLINE, NODE_FINAL_AGENT, NODE_ADMIN_DIRECT):
        graph.add_edge(terminal, END)

    return graph.compile()


@lru_cache(maxsize=1)
def get_compiled_graph():
    return build_graph()


def render_graph_mermaid() -> str:
    """Mermaid source of the compiled workflow, for documentation."""
    return get_compiled_graph().get_graph().draw_mermaid()
