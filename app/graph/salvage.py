"""Answers a turn that ran out of time from the evidence it had already gathered.

Without this, a turn past TURN_TIMEOUT_SECONDS is answered only by `timeout_reply`: an apology naming the steps
that did not finish, and none of the data that did come back. What is wanted instead is the answer that data
supports, with the missing parts named — so this module keeps the graph's latest state within reach of the
timeout handler and writes that answer from it.

Two pieces, kept in one module because neither is any use without the other:

- `TurnSnapshot` / `record_state` / `latest_state`: the most recent state the graph produced. The turn limit is
  an `asyncio.timeout`, which answers an overrun by cancelling the turn; that unwinds `run_turn` and takes its
  `final_state` with it, so the state has to be held somewhere the cancellation does not reach. The holder is
  created once per turn and then only ever mutated, never re-`set`, so a mutation from inside a task that copied
  the context is still visible to the handler that reads it.

- `salvage_answer`: builds the answer from that snapshot, or returns None when there is nothing worth answering
  from, in which case the caller sends the plain timeout reply as before.

Nothing here raises: a salvage that fails for any reason is a salvage that did not happen, and the caller still
has `timeout_reply` to fall back on.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from app.agents.final_agent import FinalAgent
from app.constants import OUTCOME_TIMEOUT_PARTIAL
from app.graph.state import GraphState
from app.graph.step_text import AGENT_AREAS, FALLBACK_AREA
from app.prompts.final_agent import FINAL_TIMEOUT_INSTRUCTION, FINAL_TIMEOUT_UNFINISHED
from app.schemas.final_response import FinalAnswer
from app.services.output_reducer import build_evidence
from app.utils.humanize import join_items
from app.utils.logger import logger, preview


@dataclass
class TurnSnapshot:
    """The latest state the graph has produced, held so it survives the turn being cancelled."""

    state: GraphState | None = field(default=None)

    def update(self, state: GraphState) -> None:
        self.state = state


current_snapshot: ContextVar[TurnSnapshot | None] = ContextVar("current_turn_snapshot", default=None)


def record_state(state: GraphState) -> None:
    """Note the state the graph has just reached. A turn with no holder (any entrypoint that did not open one)
    simply records nothing."""
    snapshot = current_snapshot.get()
    if snapshot is not None:
        snapshot.update(state)


def latest_state() -> GraphState | None:
    snapshot = current_snapshot.get()
    return snapshot.state if snapshot is not None else None


def _unfinished_areas(state: GraphState) -> list[str]:
    """What the plan set out to look up and never got back, in the RM's terms.

    Only the lookups that returned nothing at all. A lookup that ran and failed is already described to the final
    agent in <retrieval_issues>, which is built from the agent results and needs nothing from here.
    """
    plan = state.get("plan")
    returned = set(state.get("agent_results") or {})
    areas: list[str] = []
    for agent in plan.agents if plan else []:
        if agent in returned:
            continue
        area = AGENT_AREAS.get(agent, FALLBACK_AREA)
        if area not in areas:
            areas.append(area)
    return areas


def _instruction(state: GraphState) -> str:
    areas = _unfinished_areas(state)
    if not areas:
        return FINAL_TIMEOUT_INSTRUCTION
    return FINAL_TIMEOUT_INSTRUCTION + FINAL_TIMEOUT_UNFINISHED.format(unfinished=join_items(areas))


def _with_evidence(state: GraphState) -> GraphState | None:
    """The state the answer is written from, with evidence in it; None when there is nothing to answer from.

    The turn may have run out of time before reduce_outputs, so the evidence is built here when it is missing.
    That build is pure text assembly over the agent results (no LLM, no I/O), which is what makes it safe to do
    inside the little time the turn has left.
    """
    evidence = state.get("evidence") or {}
    if any((text or "").strip() for text in evidence.values()):
        return state
    results = state.get("agent_results") or {}
    if not results:
        return None
    reduced = build_evidence(results)
    if not any((text or "").strip() for text in reduced.evidence.values()):
        return None
    return {**state, "evidence": reduced.evidence, "citation_references": reduced.references}


async def salvage_answer(*, limit_seconds: float) -> FinalAnswer | None:
    """The answer for a turn that ran out of time, or None to fall back to the plain timeout reply.

    None whenever there is nothing honest to say: no state was captured, no lookup returned anything usable, the
    answer could not be written inside `limit_seconds`, or it came back degraded (which is the plain fallback
    disclaimer, and strictly less informative than the timeout reply, which at least lists the unfinished steps).
    """
    state = latest_state()
    if state is None:
        logger.info("[SALVAGE] no_snapshot; sending the plain timeout reply")
        return None
    enriched = _with_evidence(state)
    if enriched is None:
        logger.info(
            "[SALVAGE] nothing_gathered agents=%s; sending the plain timeout reply",
            list((state.get("agent_results") or {}).keys()),
        )
        return None
    try:
        async with asyncio.timeout(limit_seconds):
            answer = await FinalAgent().write(enriched, extra_instruction=_instruction(enriched))
    except TimeoutError:
        logger.warning(
            "[SALVAGE] write_timed_out limit_s=%s; sending the plain timeout reply", limit_seconds
        )
        return None
    except Exception:
        logger.warning("[SALVAGE] write_failed; sending the plain timeout reply", exc_info=True)
        return None
    if answer.degraded:
        logger.warning("[SALVAGE] write_degraded; sending the plain timeout reply, which says more")
        return None
    logger.info(
        "[SALVAGE] answered evidence_agents=%s unfinished=%s citations=%s reply_length=%s reply=%s",
        list((enriched.get("evidence") or {}).keys()), _unfinished_areas(enriched), len(answer.citations),
        len(answer.markdown), preview(answer.markdown),
    )
    return answer


def salvage_audit_fields(answer: FinalAnswer) -> dict[str, Any]:
    """What the salvaged answer adds to the turn's record, for a caller that keeps one."""
    return {
        "final_output": answer.markdown,
        "citations": [citation.model_dump() for citation in answer.citations],
        "outcome": OUTCOME_TIMEOUT_PARTIAL,
    }
