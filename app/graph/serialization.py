"""Turns a GraphState into JSON and back, so an interrupted turn can be resumed from the database.

Self-contained: it only needs the state's own schemas. The Pydantic models in the state are dumped with
`model_dump(mode="json")` and rebuilt with `model_validate`; every other field is plain data and passes through.

Round-trip notes:
- `ExecutionPlan.mode` is a computed field, so it appears in the dump. Pydantic ignores unknown keys on
  validation, so it is simply dropped when the plan is rebuilt from its `stages`.
- The model validators (intent/verdict requirements, portfolio scope) run again on load. A snapshot is only ever
  written from a state that already passed them, so a valid snapshot always reloads.
- `dumps` never raises on an odd value: anything JSON cannot represent is stringified, because losing one
  metadata value is better than losing the whole checkpoint.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel

from app.schemas.agent_io import AgentResult
from app.schemas.hitl import HitlAnswer
from app.schemas.orchestrator import (
    ExecutionPlan,
    ExtractedEntities,
    OrchestratorDecision,
    PendingClarification,
)
from app.schemas.sufficiency import RefetchInstruction, SufficiencyVerdict
from app.utils.logger import logger

# state key -> model, for the three shapes a model appears in
_MODEL_FIELDS: dict[str, type[BaseModel]] = {
    "pending_clarification": PendingClarification,
    "new_pending_clarification": PendingClarification,
    "decision": OrchestratorDecision,
    "entities": ExtractedEntities,
    "plan": ExecutionPlan,
    "sufficiency": SufficiencyVerdict,
}
_MODEL_DICT_FIELDS: dict[str, type[BaseModel]] = {"agent_results": AgentResult}
_MODEL_LIST_FIELDS: dict[str, type[BaseModel]] = {
    "refetch_history": RefetchInstruction,
    "hitl_records": HitlAnswer,
}


def state_to_json(state: dict[str, Any]) -> str:
    """JSON text of the state, safe to store. Raises only if json itself fails, which `default=str` prevents."""
    payload: dict[str, Any] = {}
    for key, value in state.items():
        if value is None:
            payload[key] = None
        elif key in _MODEL_FIELDS:
            payload[key] = value.model_dump(mode="json")
        elif key in _MODEL_DICT_FIELDS:
            payload[key] = {name: item.model_dump(mode="json") for name, item in value.items()}
        elif key in _MODEL_LIST_FIELDS:
            payload[key] = [item.model_dump(mode="json") for item in value]
        else:
            payload[key] = value
    return json.dumps(payload, default=str)


def state_to_audit_json(state: dict[str, Any]) -> str:
    """The snapshot kept after a turn is over: what happened, without the bulk that made it resumable.

    Once a turn has ended its state is never replayed, so the raw material is dead weight — and it is almost all
    of the weight. Dropping it is what makes it affordable to keep every finished run for a day.

    Kept: the plan, entities, routing decision, sufficiency verdict with its grounding, conflict and guardrail
    findings, per-agent status and summary, every tool call with its arguments, errors and timing, the sources,
    the citations, the node trace and the final answer.
    Dropped, with the size recorded in its place: raw tool payloads, the consolidated evidence text, the ReAct
    thoughts and the rendered history block.
    """
    payload = json.loads(state_to_json(state))

    for result in (payload.get("agent_results") or {}).values():
        for call in result.get("tool_calls") or []:
            output = call.get("output")
            if isinstance(output, dict):
                output["content_chars"] = len(output.get("content") or "")
                output["content"] = ""
        for step in result.get("steps") or []:
            step["thought_chars"] = len(step.get("thought") or "")
            step["thought"] = ""

    evidence = payload.get("evidence") or {}
    if evidence:
        payload["evidence_chars"] = {agent: len(text or "") for agent, text in evidence.items()}
    payload["evidence"] = {}
    payload["history_block"] = ""  # reconstructible from the Unique chat; no reason to keep a second copy
    # The MCP tool schemas and prompts are only needed to run the turn; the record keeps which tools were offered.
    payload["mcp_servers"] = [
        {
            "id": server.get("id", ""),
            "name": server.get("name", ""),
            "tools": [tool.get("name", "") for tool in server.get("tools") or [] if isinstance(tool, dict)],
        }
        for server in payload.get("mcp_servers") or []
        if isinstance(server, dict)
    ]
    # A released draft is already kept as final_output and a discarded one was cleared by the gate, so the field
    # is only ever a duplicate or empty by the time a turn is over.
    payload["draft_output"] = ""
    payload["audit_snapshot"] = True  # marks the state as trimmed, so nothing mistakes it for resumable
    return json.dumps(payload, default=str)


def state_from_json(raw: str) -> dict[str, Any]:
    """Rebuild the state. A field that cannot be rebuilt is dropped with a warning rather than failing the resume:
    the graph treats a missing field as absent, which at worst costs the run that part of its progress."""
    payload = json.loads(raw or "{}")
    if not isinstance(payload, dict):
        raise ValueError(f"checkpoint state is {type(payload).__name__}, expected an object")

    state: dict[str, Any] = {}
    for key, value in payload.items():
        if value is None:
            state[key] = None
            continue
        try:
            if key in _MODEL_FIELDS:
                state[key] = _MODEL_FIELDS[key].model_validate(value)
            elif key in _MODEL_DICT_FIELDS:
                model = _MODEL_DICT_FIELDS[key]
                state[key] = {name: model.model_validate(item) for name, item in value.items()}
            elif key in _MODEL_LIST_FIELDS:
                model = _MODEL_LIST_FIELDS[key]
                state[key] = [model.model_validate(item) for item in value]
            else:
                state[key] = value
        except Exception:
            logger.warning("[RESUME] state_field_dropped field=%s; resuming without it", key, exc_info=True)
    return state
