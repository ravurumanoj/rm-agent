"""Reduce, sufficiency and final nodes."""

from __future__ import annotations

from typing import Any

from app.agents.final_agent import FinalAgent, select_cited_references
from app.agents.sufficiency import SufficiencyAgent, is_unverified, unverified_verdict
from app.constants import (
    AGENT_ADMIN,
    FALLBACK_FINAL_ANSWER,
    NODE_ADMIN_DIRECT,
    NODE_FINAL_AGENT,
    NODE_FINAL_DRAFT,
    NODE_ORCHESTRATOR,
    NODE_REDUCE_OUTPUTS,
    NODE_RELEASE_GATE,
    NODE_SUFFICIENCY,
    OUTCOME_ANSWER,
    OUTCOME_DEGRADED,
    STEP_LABELS,
    VERDICT_ASK_HUMAN,
    VERDICT_PARTIAL,
    VERDICT_REPLAN,
    VERDICT_SUFFICIENT,
)
from app.agents.base import get_shared_llm
from app.agents.formatting import format_entities
from app.config import settings
from app.graph.edges import next_after_sufficiency
from app.graph.nodes.common import NodeFn, traced_node
from app.graph.state import GraphState
from app.graph.step_text import evidence_tokens, volume_phrase
from app.schemas.agent import CitationItem
from app.schemas.orchestrator import ExtractedEntities
from app.utils.humanize import plural
from app.services.map_reduce import consolidate_tool_outputs
from app.services.observability import record_sufficiency_verdict
from app.services.output_reducer import build_evidence, reduce_agent_results
from app.utils.logger import logger, preview


def describe_evidence(update: dict[str, Any]) -> str:
    """Completed review step: how much information the answer is built from, and whether it had to be condensed.

    Both figures are the real sizes, so the RM sees the scale of what is being worked through.
    """
    after = evidence_tokens(update.get("evidence") or {})
    before = update.get("evidence_tokens_before", after)
    if update.get("evidence_map_reductions"):
        return f"Synthesised {volume_phrase(before)} of information into {volume_phrase(after)} to work from"
    return f"Went through {volume_phrase(after)} of information"


def _evidence_as_gathered(state: GraphState, seconds: float) -> dict[str, Any]:
    """Condensing ran past the node's limit: go on with the evidence as gathered, which needs no LLM call.

    Complete whenever it fits the later prompts; only evidence over that budget is cut (build_evidence).
    """
    reduced = build_evidence(state.get("agent_results") or {})
    return {
        "evidence": reduced.evidence,
        "citation_references": reduced.references,
        "evidence_map_reductions": 0,
        "evidence_tokens_before": evidence_tokens(reduced.evidence),
        "node_trace": [f"{NODE_REDUCE_OUTPUTS}:timeout"],
    }


@traced_node(NODE_REDUCE_OUTPUTS, describe=describe_evidence, on_timeout=_evidence_as_gathered)
async def reduce_outputs_node(state: GraphState) -> dict[str, Any]:
    results = state.get("agent_results") or {}
    # Rendered in full: nothing is cut by position before the LLM has read it.
    tokens_before = evidence_tokens(reduce_agent_results(results, truncate=False).evidence)
    reductions = 0
    if settings.MAP_REDUCE_ENABLED:
        # Level 2 map-reduce: the largest tool outputs are consolidated for the RM's question, each on its own so
        # its [sourceN] markers stay its own; the evidence is then rendered again from the consolidated outputs.
        results, reductions = await consolidate_tool_outputs(
            results,
            get_llm=get_shared_llm,
            resolved_query=state.get("resolved_query") or state.get("user_message", ""),
            objectives=_objectives(state),
            context=format_entities(state.get("entities") or ExtractedEntities()),
            evidence_tokens=tokens_before,
        )
    reduced = build_evidence(results)  # complete unless it still exceeds what the later prompts can take
    evidence = reduced.evidence
    logger.info(
        "[REDUCE] evidence_chars=%s references=%s map_reduced_outputs=%s",
        {agent: len(text) for agent, text in evidence.items()}, len(reduced.references), reductions,
    )
    return {
        "evidence": evidence,
        "citation_references": reduced.references,
        "evidence_map_reductions": reductions,
        "evidence_tokens_before": tokens_before,
        "node_trace": [f"{NODE_REDUCE_OUTPUTS}:{len(reduced.references)}"],
    }


def _objectives(state: GraphState) -> dict[str, str]:
    """Each agent's latest objective, the goal its evidence is consolidated for."""
    plan = state.get("plan")
    return {step.agent: step.objective for stage in (plan.stages if plan else []) for step in stage.steps}


# What the check found and what happens next, in the RM's terms. Never why: the reasons are internal.
_VERDICT_STEP_TEXT = {
    VERDICT_SUFFICIENT: "All checks passed, your question is fully covered",
    VERDICT_PARTIAL: "Checked, some details couldn't be retrieved and the answer will say which",
    VERDICT_REPLAN: "Something was still missing, going back to fetch it",
    VERDICT_ASK_HUMAN: "I need one more detail from you to finish this",
}


def describe_sufficiency(update: dict[str, Any]) -> str:
    """Completed check: passed, or what happens next. How many details are open, never which check flagged them."""
    verdict = update["sufficiency"]
    if is_unverified(verdict):
        return "Couldn't complete this check, so the answer states only what the information directly supports"
    text = _VERDICT_STEP_TEXT.get(verdict.verdict, "Checked the information gathered")
    open_items = verdict.refetch_instructions if verdict.verdict == VERDICT_REPLAN else verdict.data_gaps
    return f"{text} ({plural(len(open_items), 'detail')})" if open_items else text


def describe_final(update: dict[str, Any]) -> str:
    if update.get("outcome") == OUTCOME_DEGRADED:
        return "I couldn't put together a reliable answer this time, so I haven't shown unverified figures"
    cited = len(update.get("citations") or [])
    return "Your response is ready" + (f", backed by {plural(cited, 'reference')}" if cited else "")


def _check_unverified(update: dict[str, Any]) -> bool:
    """The check could not run (failed or ran out of time): its step shows as failed."""
    return is_unverified(update["sufficiency"])


def _answer_degraded(update: dict[str, Any]) -> bool:
    """The final answer could not be written and the safe fallback was sent: its step shows as failed."""
    return update.get("outcome") == OUTCOME_DEGRADED


def make_sufficiency_node(agent: SufficiencyAgent) -> NodeFn:
    def timed_out(state: GraphState, seconds: float) -> dict[str, Any]:
        """Past the node's limit: pass the evidence on unverified, as when the check itself fails."""
        verdict = unverified_verdict()
        record_sufficiency_verdict(verdict, state.get("replan_count", 0), unverified=True)
        return {"sufficiency": verdict, "node_trace": [f"{NODE_SUFFICIENCY}:timeout"]}

    @traced_node(NODE_SUFFICIENCY, describe=describe_sufficiency, on_timeout=timed_out, failed_when=_check_unverified)
    async def sufficiency_node(state: GraphState) -> dict[str, Any]:
        verdict = await agent.check(state)  # the agent logs and records the verdict (or that it is unverified)
        update: dict[str, Any] = {"sufficiency": verdict, "node_trace": [f"{NODE_SUFFICIENCY}:{verdict.verdict}"]}
        if verdict.verdict == VERDICT_REPLAN:
            update["refetch_history"] = verdict.refetch_instructions
        return update

    return sufficiency_node


def make_final_node(agent: FinalAgent) -> NodeFn:
    @traced_node(NODE_FINAL_AGENT, describe=describe_final, failed_when=_answer_degraded)
    async def final_node(state: GraphState) -> dict[str, Any]:
        # The only writer allowed to stream live: this answer is the turn's answer. final_draft (which the gate may
        # discard) and the timeout salvage call write() without it.
        answer = await agent.write(state, stream_to_chat=True)
        return {
            "final_output": answer.markdown,
            "citations": [citation.model_dump() for citation in answer.citations],
            "native_reply": answer.native,
            "outcome": OUTCOME_DEGRADED if answer.degraded else OUTCOME_ANSWER,
            "node_trace": [NODE_FINAL_AGENT],
        }

    return final_node


# --- the administrative agent's answer, delivered as it stands (ADMIN_DIRECT_ANSWER) ------------------------------


@traced_node(NODE_ADMIN_DIRECT, describe=describe_final, failed_when=_answer_degraded)
async def admin_direct_node(state: GraphState) -> dict[str, Any]:
    """Make the administrative agent's answer the turn's answer. No LLM call and no I/O.

    Reached only when the whole turn was planned for that agent and its one call came back with an answer
    (app/graph/edges.py: next_after_stage_join, app/graph/direct_answer.py), so there is nothing here to merge,
    weigh or write: the assistant already answered the RM's question in prose, with its sources.

    The evidence is still built, exactly as reduce_outputs builds it minus the map-reduce consolidation. That
    one pass is what registers the sources, so the answer carries the same [sourceN] markers and the same
    numbered references it would have carried the long way round - and the state a later reader sees (the
    checkpoint, the audit record, the evaluators) has the same shape as on any other turn.
    """
    reduced = build_evidence(state.get("agent_results") or {})
    text = (reduced.answers.get(AGENT_ADMIN) or "").strip()
    if not text:
        # Unreachable through the edge, which requires a non-empty summary; only an answer that was nothing but
        # source tokens could empty it here. Say so rather than deliver a blank reply.
        logger.error("[ADMIN-DIRECT] empty_answer references=%s; sending the fallback reply", len(reduced.references))
        return {
            "evidence": reduced.evidence,
            "citation_references": reduced.references,
            "final_output": FALLBACK_FINAL_ANSWER,
            "citations": [],
            "outcome": OUTCOME_DEGRADED,
            "node_trace": [f"{NODE_ADMIN_DIRECT}:empty"],
        }
    cited = select_cited_references(text, reduced.references)
    logger.info(
        "[ADMIN-DIRECT] answered references=%s cited=%s reply_length=%s reply=%s",
        len(reduced.references), len(cited), len(text), preview(text),
    )
    return {
        "evidence": reduced.evidence,
        "citation_references": reduced.references,
        "final_output": text,
        "citations": [CitationItem(**ref).model_dump() for ref in cited],
        "outcome": OUTCOME_ANSWER,
        "node_trace": [f"{NODE_ADMIN_DIRECT}:{len(cited)}"],
    }


# --- parallel sufficiency check and answer (PARALLEL_SUFFICIENCY_AND_FINAL) ---------------------------------------
# Only wired into the graph when the flag is on; the sequential pipeline above is untouched by any of it.


def _no_draft(reason: str) -> dict[str, Any]:
    """No usable draft, so release_gate falls through to final_agent, which writes the answer with the report."""
    return {"draft_output": "", "draft_citations": [], "node_trace": [f"{NODE_FINAL_DRAFT}:{reason}"]}


def make_final_draft_node(agent: FinalAgent) -> NodeFn:
    """Writes the answer from the evidence alone, at the same time as the check, without its findings.

    The draft is held in draft_output until release_gate decides its fate. A draft that could not be written
    (degraded, timed out or raised) is simply left empty: the gate then runs final_agent in the normal way, so a
    failure here costs a second call but never costs the turn its answer.
    """

    def timed_out(state: GraphState, seconds: float) -> dict[str, Any]:
        logger.warning("[FINAL] draft_timed_out limit_s=%s; the answer is written after the check instead", seconds)
        return _no_draft("timeout")

    # span=False: the draft is plumbing, not a step of the turn worth its own node in the trace. Its LLM call is
    # still traced and still named after it ("llm.final_draft"), so the cost and latency of writing the draft stay
    # visible; what is left out is only the wrapper around it.
    @traced_node(NODE_FINAL_DRAFT, on_timeout=timed_out, span=False)
    async def final_draft_node(state: GraphState) -> dict[str, Any]:
        answer = await agent.write(state)
        if answer.degraded:
            # The fallback disclaimer is not worth releasing: let the gate try again with the check's report.
            return _no_draft("degraded")
        return {
            "draft_output": answer.markdown,
            "draft_citations": [citation.model_dump() for citation in answer.citations],
            "node_trace": [NODE_FINAL_DRAFT],
        }

    return final_draft_node


def _gate_label(state: GraphState) -> str | None:
    """"Writing your response" only when the draft is about to be released, and no step at all otherwise.

    None on the two paths where the gate is not the end of the writing: a verdict that loops back, where the RM
    would be told their response is ready moments before the draft is discarded and another round starts; and a
    gate with no draft to promote, where final_agent runs next and opens this same step itself.
    """
    if not isinstance(state, dict) or not state.get("draft_output"):
        return None
    return None if next_after_sufficiency(state) == NODE_ORCHESTRATOR else STEP_LABELS[NODE_RELEASE_GATE]


# span=False, as for the other bookkeeping nodes (stage_dispatch, stage_join): the gate makes a decision and
# nothing else, so a node of its own in the trace would only add a row to read past.
@traced_node(NODE_RELEASE_GATE, describe=describe_final, label=_gate_label, failed_when=_answer_degraded, span=False)
async def release_gate_node(state: GraphState) -> dict[str, Any]:
    """Decides what becomes of the draft once the check has returned. No LLM call and no I/O.

    Releasing is the same decision as the sequential pipeline's: next_after_sufficiency is reused rather than
    re-stated, so the two can never drift apart. A verdict that loops back discards the draft — and clears it,
    so the next round can never promote this round's stale answer.
    """
    verdict = state.get("sufficiency")
    draft = state.get("draft_output") or ""
    if next_after_sufficiency(state) == NODE_ORCHESTRATOR:
        logger.info(
            "[GATE] draft_discarded verdict=%s replans=%s; the turn loops back and the draft is cleared",
            getattr(verdict, "verdict", "-"), state.get("replan_count", 0),
        )
        return {"draft_output": "", "draft_citations": [], "node_trace": [f"{NODE_RELEASE_GATE}:discarded"]}
    if not draft:
        logger.info("[GATE] no_draft verdict=%s; the answer is written now", getattr(verdict, "verdict", "-"))
        return {"node_trace": [f"{NODE_RELEASE_GATE}:regenerate"]}
    logger.info(
        "[GATE] draft_released verdict=%s unverified=%s grounding_issues=%s conflicts=%s guardrail_issues=%s "
        "data_gaps=%s reply_length=%s; the draft was written without these findings",
        getattr(verdict, "verdict", "-"), is_unverified(verdict),
        len(getattr(verdict, "grounding_issues", []) or []), len(getattr(verdict, "conflicts", []) or []),
        len(getattr(verdict, "guardrail_issues", []) or []), len(getattr(verdict, "data_gaps", []) or []), len(draft),
    )
    return {
        "final_output": draft,
        "citations": state.get("draft_citations") or [],
        "outcome": OUTCOME_ANSWER,
        "node_trace": [f"{NODE_RELEASE_GATE}:released"],
    }
