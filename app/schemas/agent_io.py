"""Input and output contracts shared by all sub-agents."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.components.react.models import ReActStep, SourceItem, ToolCallRecord
from app.constants import AGENT_STATUS_OK
from app.schemas.hitl import HitlAnswer
from app.schemas.orchestrator import AgentId, ExtractedEntities


class AgentTask(BaseModel):
    """Work order the orchestrator hands to a sub-agent."""

    agent: AgentId = Field(..., description="Agent that must execute the task.")
    objective: str = Field(..., description="Standalone statement of what the agent must retrieve or answer.")
    rm_message: str = Field(default="", description="The RM's latest message exactly as typed, for context.")
    conversation_summary: str = Field(
        default="", description="Orchestrator's summary of the earlier conversation relevant to this request."
    )
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities, description="Scoping entities.")
    client_contacts: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "Account ID -> the client email addresses on file for this RM. The only source of an address for a "
            "mailbox search; an account that is absent has none, and no address may be guessed for it."
        ),
    )
    handoff_context: str = Field(
        default="",
        description="Findings from other agents the task may build on. Empty when nothing precedes this step.",
    )
    extra_instruction: str = Field(default="", description="Re-fetch or refinement guidance. Empty on first pass.")
    hitl_notes: str = Field(
        default="",
        description=(
            "What the RM has already confirmed this turn, rendered for the prompt. Treat it as settled: do not "
            "ask about those points again, and work to what was agreed."
        ),
    )
    attempt: int = Field(default=1, ge=1, description="1 for the first pass, incremented on each re-fetch.")
    stage: int = Field(default=1, ge=1, description="Plan stage the task runs in (1-based); a stage's tasks run in parallel.")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Request metadata such as client_id.")
    mcp_servers: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "MCP servers and tools Unique resolved for the turn (payload.mcpServers), as kept in the graph state. "
            "The agent's tool provider picks the servers bound to the agent from it."
        ),
    )


class AgentResult(BaseModel):
    """Result every sub-agent returns to the graph."""

    agent: AgentId = Field(..., description="Agent that produced the result.")
    attempt: int = Field(default=1, description="Attempt number this result belongs to.")
    status: str = Field(
        default=AGENT_STATUS_OK,
        description="ok: all calls succeeded. partial: some failed. no_data: nothing retrieved. error: failed.",
    )
    summary: str = Field(default="", description="Agent's own merged findings, grounded in its tool outputs.")
    tool_calls: list[ToolCallRecord] = Field(default_factory=list, description="Every tool call that was made.")
    steps: list[ReActStep] = Field(default_factory=list, description="ReAct reasoning trace; empty for non-ReAct agents.")
    sources: list[SourceItem] = Field(default_factory=list, description="De-duplicated sources from successful calls.")
    iterations: int = Field(default=0, description="Number of LLM reasoning iterations used.")
    terminated_reason: str = Field(
        default="",
        description="Why the loop ended: final_answer, max_iterations, repeated_calls, llm_error or single_call.",
    )
    error: str | None = Field(default=None, description="Agent-level error, when the agent itself failed.")
    # An agent runs with only its AgentTask for input, so this is how anything it settled with the RM mid-run
    # gets back to the graph: the agent node copies it into state["hitl_records"].
    hitl: list[HitlAnswer] = Field(
        default_factory=list,
        description="Questions this agent put to the RM while it ran, and what was decided.",
    )
    # What the agent could have called, not what it did (tool_calls holds that). The sufficiency check needs both
    # to tell "had the tool and skipped it" from "no tool covers this": only the first is worth another round.
    available_tools: list[str] = Field(
        default_factory=list,
        description="Names of the tools this agent was able to call on this run.",
    )
