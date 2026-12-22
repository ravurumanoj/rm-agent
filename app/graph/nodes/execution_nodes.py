"""Execution nodes: stage dispatch, the three agent nodes and the stage join.

None of them opens a node span: dispatch and join only do stage bookkeeping (no I/O, LLM or tool call), and each
agent opens its own AGENT span, which is the agent's node in the trace and the agent graph.
"""

from __future__ import annotations

from typing import Any, Protocol

from app.agents.agent_result import build_agent_result
from app.components.resilience import AUTH_REQUIRED, CIRCUIT_OPEN, ENTITLEMENT_DENIED, TIMED_OUT, ErrorKind
from app.constants import (
    AGENT_ADMIN,
    AGENT_STATUS_ERROR,
    AGENT_STATUS_NO_DATA,
    AGENT_STATUS_PARTIAL,
    AGENT_TERMINATED_TIMEOUT,
    CITATION_FIELDS,
    NODE_STAGE_DISPATCH,
    NODE_STAGE_JOIN,
    agent_step_name,
)
from app.graph.nodes.common import NodeFn, traced_node
from app.graph.state import AgentNodeInput, GraphState
from app.graph.step_text import result_tokens, stage_label, volume_phrase
from app.schemas.agent_io import AgentResult, AgentTask
from app.services.call_descriptor import normalize_key
from app.utils.humanize import join_items, plural
from app.utils.logger import logger


class SupportsRun(Protocol):
    agent_id: str

    async def run(self, task: AgentTask) -> AgentResult: ...


@traced_node(NODE_STAGE_DISPATCH, span=False, label=stage_label)
async def stage_dispatch_node(state: GraphState) -> dict[str, Any]:
    """Marks a stage boundary; the fan-out to agent nodes happens on the outgoing conditional edge."""
    stage = state.get("current_stage", 0)
    plan = state.get("plan")
    agents = [step.agent for step in plan.stages[stage].steps] if plan and stage < len(plan.stages) else []
    logger.info(
        "[GRAPH] dispatch stage=%s/%s mode=%s agents=%s",
        stage + 1, len(plan.stages) if plan else 0, plan.mode if plan else "-", agents,
    )
    return {"node_trace": [f"{NODE_STAGE_DISPATCH}:{stage + 1}"]}


def describe_agent_result(update: dict[str, Any]) -> str:
    """Completed agent step: what came back and how much work it took.

    The effort is shown as counts only - how many lookups, how much information, how many sources - so the RM can
    see why a step took as long as it did. No tool is ever named.
    """
    (result,) = update["agent_results"].values()
    name = agent_step_name(result.agent)
    if result.status == AGENT_STATUS_ERROR:
        return f"{name}: couldn't retrieve this information{_failure_reason(result)}"
    if result.status == AGENT_STATUS_NO_DATA:
        return f"{name}: nothing found for this request"

    if result.agent == AGENT_ADMIN:  # one question to the firm's knowledge assistant, so a lookup count adds nothing
        headline = "answer received"
    else:
        headline = "some of the data retrieved" if result.status == AGENT_STATUS_PARTIAL else "data retrieved"
        if result.tool_calls:
            headline += f" in {plural(len(result.tool_calls), 'lookup')}"
    details = []
    tokens = result_tokens(result)
    if tokens:
        details.append(volume_phrase(tokens))
    if result.sources:
        details.append(plural(len(result.sources), "source"))
    connectors = _unconnected(result)
    if connectors:
        accounts = _refused_accounts(result, AUTH_REQUIRED)
        refused = f" or not authorized for {accounts}" if accounts else ""
        details.append(f"{_connector_phrase(connectors)} not connected{refused}")
    denied = _refused_accounts(result, ENTITLEMENT_DENIED)
    if denied:
        details.append(f"not authorized for {denied}")
    return f"{name}: {headline}" + (f" ({', '.join(details)})" if details else "")


# Argument names that carry an account or portfolio ID: the citation spec's own list (app/constants.py).
_ACCOUNT_KEYS = frozenset(
    key for field in CITATION_FIELDS if field.label == "Account" for keys in field.slots.values() for key in keys
)


def _refused_accounts(result: AgentResult, error_kind: str) -> str:
    """"accounts 1111 and 2222": the account IDs the calls refused with error_kind asked for; "" when none is known."""
    ids: list[str] = []
    for record in result.tool_calls:
        if record.succeeded or record.error_kind != error_kind:
            continue
        for key, value in record.arguments.items():
            if normalize_key(key) not in _ACCOUNT_KEYS:
                continue
            for item in value if isinstance(value, list) else [value]:
                if str(item).strip() and str(item) not in ids:
                    ids.append(str(item))
    return f"{'account' if len(ids) == 1 else 'accounts'} {join_items(ids)}" if ids else ""


def _unconnected(result: AgentResult) -> list[str]:
    """Connectors the RM has to enable; "" for one whose name is unknown (it never came with the event)."""
    return sorted({
        record.connector for record in result.tool_calls if not record.succeeded and record.error_kind == AUTH_REQUIRED
    })


def _connector_phrase(connectors: list[str]) -> str:
    named = [name for name in connectors if name]
    if not named:
        return "the data connector"
    return f"the {' and '.join(named)} connector{'s' if len(named) > 1 else ''}"


def _failure_reason(result: AgentResult) -> str:
    """Why an agent retrieved nothing, as a plain clause for its step; empty when there is no plain reason to give."""
    connectors = _unconnected(result)
    if connectors:
        phrase = _connector_phrase(connectors)
        verb = "are" if phrase.endswith("connectors") else "is"
        accounts = _refused_accounts(result, AUTH_REQUIRED)
        if accounts:  # a missing login and an account the RM may not see can come back as the same refusal
            return (
                f", {phrase} {verb} not connected or you're not authorized for {accounts} "
                "(if not connected, use Connect above the message box)"
            )
        return f", {phrase} {verb} not connected (use Connect above the message box)"
    kinds = {record.error_kind for record in result.tool_calls if not record.succeeded}
    # Said before the technical reasons, and without mentioning Connect: the source answered, it just will not
    # hand this data to this user, and there is nothing for them to press.
    if ENTITLEMENT_DENIED in kinds:
        accounts = _refused_accounts(result, ENTITLEMENT_DENIED)
        return f", you're not authorized for {accounts}" if accounts else ", that data isn't available to you"
    if result.terminated_reason == AGENT_TERMINATED_TIMEOUT or TIMED_OUT in kinds:
        return ", it took too long to respond"
    if result.error or kinds & {ErrorKind.RETRYABLE.value, CIRCUIT_OPEN}:
        return ", a service it depends on is temporarily unavailable"
    return ""


def agent_failed(update: dict[str, Any]) -> bool:
    """The agent's step shows as failed when it retrieved nothing because its calls, or the agent itself, failed."""
    return any(result.status == AGENT_STATUS_ERROR for result in update["agent_results"].values())


def make_agent_node(agent: SupportsRun, node_name: str) -> NodeFn:
    def timed_out(payload: AgentNodeInput, seconds: float) -> dict[str, Any]:
        """Past the node's limit: an error result, so the check and the answer report this data as not retrieved."""
        result = build_agent_result(
            payload["task"],
            records=[],
            summary="",
            terminated_reason=AGENT_TERMINATED_TIMEOUT,
            error=f"Timed out: no result within {seconds:.0f}s, so none of this agent's data is available.",
        )
        return {"agent_results": {result.agent: result}, "node_trace": [f"{node_name}:timeout"]}

    @traced_node(node_name, describe=describe_agent_result, span=False, on_timeout=timed_out, failed_when=agent_failed)
    async def agent_node(payload: AgentNodeInput) -> dict[str, Any]:
        # The agent logs its own run (objective, tool calls, status); this node only records the result.
        result = await agent.run(payload["task"])
        return {
            "agent_results": {result.agent: result},
            # Lifted out of the result so every later node reads it the same way, wherever it was decided.
            "hitl_records": list(result.hitl),
            "node_trace": [f"{node_name}:{result.status}"],
        }

    return agent_node


@traced_node(NODE_STAGE_JOIN, span=False)
async def stage_join_node(state: GraphState) -> dict[str, Any]:
    """Runs once all agents of the stage have returned, then advances to the next stage."""
    next_stage = state.get("current_stage", 0) + 1
    return {"current_stage": next_stage, "node_trace": [f"{NODE_STAGE_JOIN}:{next_stage}"]}
