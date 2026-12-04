"""Builds the AgentTask work orders for the current stage, including handoff from earlier results."""

from __future__ import annotations

from app.agents.formatting import format_hitl_records
from app.constants import AGENT_DISPLAY_NAMES, AGENT_STATUS_ERROR, AGENT_STATUS_NO_DATA, HANDOFF_MAX_CHARS
from app.graph.state import GraphState
from app.schemas.agent_io import AgentResult, AgentTask
from app.schemas.orchestrator import ExtractedEntities
from app.services.citations import strip_source_ref_tokens
from app.utils.logger import logger


def build_handoff_context(results: dict[str, AgentResult], *, max_chars: int = HANDOFF_MAX_CHARS) -> str:
    """Findings of agents that are not running in this stage, trimmed to a shared budget."""
    usable = [
        (agent, result)
        for agent, result in results.items()
        if result.summary.strip() and result.status not in (AGENT_STATUS_ERROR, AGENT_STATUS_NO_DATA)
    ]
    if not usable:
        return ""
    budget = max(200, max_chars // len(usable))
    lines = []
    trimmed = []
    for agent, result in usable:
        summary = " ".join(strip_source_ref_tokens(result.summary).split())
        if len(summary) > budget:
            trimmed.append(f"{agent}:{len(summary)}->{budget}")
            summary = summary[: budget - 3] + "..."
        lines.append(f"- {AGENT_DISPLAY_NAMES.get(agent, agent)}: {summary}")
    if trimmed:
        logger.warning("[GRAPH] handoff_trimmed budget_chars=%s trimmed=%s", budget, trimmed)
    return "\n".join(lines)


def build_stage_tasks(state: GraphState) -> list[AgentTask]:
    plan = state.get("plan")
    stage_index = state.get("current_stage", 0)
    if plan is None or stage_index >= len(plan.stages):
        return []

    stage = plan.stages[stage_index]
    running = {step.agent for step in stage.steps}
    handoff = build_handoff_context(
        {agent: result for agent, result in (state.get("agent_results") or {}).items() if agent not in running}
    )
    attempt = state.get("replan_count", 0) + 1
    entities = state.get("entities") or ExtractedEntities()
    logger.debug(
        "[GRAPH] stage_tasks stage=%s agents=%s attempt=%s portfolio_ids=%s handoff_from=%s handoff_chars=%s",
        stage_index + 1, sorted(running), attempt, entities.portfolio_ids,
        sorted(agent for agent in (state.get("agent_results") or {}) if agent not in running), len(handoff),
    )

    return [
        AgentTask(
            agent=step.agent,
            objective=step.objective,
            rm_message=state.get("user_message", ""),
            conversation_summary=state.get("conversation_summary", ""),
            entities=entities,
            client_contacts=state.get("client_contacts") or {},
            handoff_context=handoff,
            # Whatever the RM has already settled this turn, so an agent never works against their decision.
            hitl_notes=format_hitl_records(state.get("hitl_records") or []),
            extra_instruction=step.extra_instruction,
            attempt=attempt,
            stage=stage_index + 1,
            metadata=state.get("metadata") or {},
            mcp_servers=state.get("mcp_servers") or [],
        )
        for step in stage.steps
    ]
