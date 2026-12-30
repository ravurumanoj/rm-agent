"""Shared vocabulary for the progress steps the RM sees in the chat, and for the reply of a turn that timed out.

Two rules hold for everything built here, and for the describe_* functions in app/graph/nodes that use it:
- Business language only. An RM never reads a tool name, an agent id, a node name or an internal check.
- Size and effort are shown as counts, so a long wait has a visible reason: how many lookups were made and how
  much information the model is working through.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from app.components.map_reduce.chunking import estimate_tokens
from app.components.react.models import ToolCallRecord
from app.config import settings
from app.constants import AGENT_ADMIN, AGENT_CLIENT_INTERACTION, AGENT_PORTFOLIO, AGENT_TO_NODE, agent_step_name
from app.schemas.agent_io import AgentResult
from app.utils.humanize import compact_number, duration_phrase, join_items

# What each agent looks into, in the RM's own terms. Used instead of the agent id wherever a step names the work.
AGENT_AREAS = {
    AGENT_PORTFOLIO: "portfolio data",
    AGENT_CLIENT_INTERACTION: "client interactions",
    AGENT_ADMIN: "the firm's policies and procedures",
}
FALLBACK_AREA = "the information needed"


def areas_phrase(agents: Iterable[str]) -> str:
    """"portfolio data and client interactions" for the agents given, in order and without repeats."""
    areas: list[str] = []
    for agent in agents:
        area = AGENT_AREAS.get(agent)
        if area and area not in areas:
            areas.append(area)
    return join_items(areas) or FALLBACK_AREA


def volume_phrase(tokens: int) -> str:
    """How much the model is handling: "~45K tokens". The scale is the point, not the exact figure."""
    return f"~{compact_number(tokens)} tokens"


def evidence_tokens(evidence: dict[str, str]) -> int:
    """Size of the merged evidence that goes into the answer."""
    return sum(estimate_tokens(text) for text in evidence.values())


def retrieved_tokens(records: Iterable[ToolCallRecord]) -> int:
    """Size of what the calls brought back before any condensing: the same figure when the data arrives and after
    map-reduce has condensed it, so the live step and the agent's closing step agree."""
    return sum(
        record.reduced_from_tokens or estimate_tokens(record.output.content, settings.MAP_REDUCE_CHARS_PER_TOKEN)
        for record in records
        if record.output is not None and not record.no_data
    )


def result_tokens(result: AgentResult) -> int:
    """Size of everything this agent's successful calls brought back."""
    return retrieved_tokens(result.tool_calls)


def stage_label(state: Any) -> str | None:
    """Running text of a stage: which areas this round of the plan brings in, and where it sits in the plan.

    None when there is no stage to announce, which leaves the step out entirely.
    """
    if not isinstance(state, dict):
        return None
    plan = state.get("plan")
    index = state.get("current_stage", 0)
    if plan is None or index >= len(plan.stages):
        return None
    areas = areas_phrase(step.agent for step in plan.stages[index].steps)
    if len(plan.stages) == 1:
        return f"Bringing in {areas}"
    return f"Step {index + 1} of {len(plan.stages)}: bringing in {areas}"


# --- steps and replies of work that did not finish ---------------------------------------------------------------

# How a step that did not finish closes, after who or what it was: "Writing your response: couldn't be completed".
STEP_REASON_FAILED = "couldn't be completed"
STEP_REASON_TIMED_OUT = "took too long, so it was stopped"
STEP_REASON_CANCELLED = "stopped at your request"
# The step shown when the RM pressed Stop between two steps.
STEP_STOPPED_TEXT = "Stopped at your request"
# The step shown when the request ran out of time and the answer was written from what had been gathered by then
# (app/graph/salvage.py). The steps that were cut off are already closed as failed above it, so this one says
# what the RM is actually getting.
STEP_TIMEOUT_PARTIAL_TEXT = "Writing your response from what I was able to gather in time"

_NODE_AGENTS = {node: agent for agent, node in AGENT_TO_NODE.items()}


def failed_step_text(node: str, running_text: str, reason: str) -> str:
    """Closing text of a step that did not finish: the agent's name (or the step's own text), then the reason."""
    agent = _NODE_AGENTS.get(node)
    return f"{agent_step_name(agent) if agent else running_text}: {reason}"


def unfinished_work(node: str, running_text: str) -> str:
    """What a step was doing, for a reply that lists it as not completed: "Looking up portfolio data"."""
    agent = _NODE_AGENTS.get(node)
    return f"Looking up {AGENT_AREAS.get(agent, FALLBACK_AREA)}" if agent else running_text


def timeout_reply(limit_seconds: float, unfinished: Sequence[str], *, whole_request: bool) -> str:
    """Reply of a turn that ran out of time: which limit it hit and the work it could not complete.

    whole_request: the turn limit was hit (False: one step of it ran past its own limit).
    """
    what = "your request" if whole_request else "part of your request"
    lines = [f"Sorry, {what} took longer than {duration_phrase(limit_seconds)}, so I stopped before finishing the answer."]
    if unfinished:
        lines += ["", "These steps couldn't be completed:", *(f"- {item}" for item in unfinished)]
    lines += [
        "",
        "Please try again in a few minutes, or narrow the request, for example to one client, one portfolio or a "
        "shorter period.",
    ]
    return "\n".join(lines)
