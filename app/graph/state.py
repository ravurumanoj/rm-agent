"""Graph state: the single source of truth that flows through every node."""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from app.schemas.agent_io import AgentResult, AgentTask
from app.schemas.hitl import HitlAnswer
from app.schemas.orchestrator import (
    ExecutionPlan,
    ExtractedEntities,
    OrchestratorDecision,
    PendingClarification,
)
from app.schemas.sufficiency import RefetchInstruction, SufficiencyVerdict


def merge_agent_results(left: dict[str, AgentResult] | None, right: dict[str, AgentResult] | None) -> dict[str, AgentResult]:
    """Parallel agents write to different keys; a re-run overwrites its own earlier result."""
    return {**(left or {}), **(right or {})}


def append_trace(left: list[str] | None, right: list[str] | None) -> list[str]:
    return [*(left or []), *(right or [])]


def append_refetch_history(
    left: list[RefetchInstruction] | None, right: list[RefetchInstruction] | None
) -> list[RefetchInstruction]:
    return [*(left or []), *(right or [])]


def append_hitl(left: list[HitlAnswer] | None, right: list[HitlAnswer] | None) -> list[HitlAnswer]:
    """Everything settled with the RM this turn, in the order it was settled; agents of one stage append too."""
    return [*(left or []), *(right or [])]


class AgentNodeInput(TypedDict):
    """Payload sent to an agent node when a stage fans out."""

    task: AgentTask


class GraphState(TypedDict, total=False):
    # Request
    session_id: str
    user_message: str
    history_block: str
    metadata: dict[str, Any]
    pending_clarification: PendingClarification | None
    # Where the reply goes and who it is for: the Unique chat context (chat, assistant and placeholder message
    # ids plus the acting user). Carried in the state so it survives into the checkpoint and the audit record.
    chat_context: dict[str, Any]
    # The model the RM picked for this turn; empty means the configured default chain.
    requested_model: str
    # MCP servers and tools Unique resolved for this turn (webhook payload.mcpServers), as plain JSON. Kept in the
    # state so the checkpoint carries them and a resumed run calls the same tools as the turn that started it.
    mcp_servers: list[dict[str, Any]]
    # Set only on a run restored from a checkpoint: the node the graph re-enters at (app/graph/resume.py).
    # Absent on a normal turn, which always starts at the orchestrator.
    resume_from: str

    # Orchestrator
    phase: str
    decision: OrchestratorDecision | None
    resolved_query: str
    conversation_summary: str
    entities: ExtractedEntities
    # Account ID -> the client email addresses stored for this RM, resolved once after the orchestrator decides
    # so the agents and their tools never have to guess one. Empty for accounts with nothing on file.
    client_contacts: dict[str, list[str]]
    plan: ExecutionPlan | None
    current_stage: int

    # Execution  
    agent_results: Annotated[dict[str, AgentResult], merge_agent_results]
    evidence: dict[str, str]
    evidence_map_reductions: int  # agent evidence blocks consolidated by level-2 map-reduce
    evidence_tokens_before: int  # evidence size before that consolidation, shown in the progress step
    citation_references: list[dict[str, Any]]

    # Sufficiency loop
    sufficiency: SufficiencyVerdict | None
    replan_count: int
    refetch_history: Annotated[list[RefetchInstruction], append_refetch_history]

    # Human in the loop: what the RM was asked mid-turn and what was decided. Every later node reads these, so
    # an answer is never lost in a prompt string, and the final answer can say what it assumed.
    hitl_records: Annotated[list[HitlAnswer], append_hitl]
    hitl_rounds: int  # questions already put to the RM this turn; capped by HITL_MAX_ROUNDS_PER_TURN

    # Output
    # Written only when the sufficiency check and the answer run in parallel (PARALLEL_SUFFICIENCY_AND_FINAL):
    # the answer drafted from the evidence alone, which release_gate either promotes to final_output or drops.
    # Deliberately not final_output: a draft the gate discards must never be mistaken for the turn's answer by
    # anything that reads the state later (the checkpoint, the audit record, a resumed run).
    draft_output: str
    draft_citations: list[dict[str, Any]]
    final_output: str
    citations: list[dict[str, Any]]
    # Set by final_agent only when Unique streamed that exact answer live into the RM's message (FinalAnswer.native):
    # delivery then confirms Unique's own text and references instead of replaying and re-rendering ours.
    native_reply: dict[str, Any] | None
    outcome: str
    new_pending_clarification: PendingClarification | None
    node_trace: Annotated[list[str], append_trace]
