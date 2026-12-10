"""Multi-purpose sufficiency check: coverage, grounding, re-fetch instructions and questions for the RM."""

from __future__ import annotations

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.base import BaseAgent
from app.agents.formatting import (
    format_empty_lookups,
    format_entities,
    format_hitl_records,
    format_metadata_block,
    format_plan,
    format_refetch_instructions,
    format_retrieval_issues,
)
from app.components.structured_output import invoke_structured, schema_instructions
from app.config import settings
from app.constants import AGENT_STATUS_ERROR, VERDICT_PARTIAL, VERDICT_REPLAN, VERDICT_SUFFICIENT
from app.graph.state import GraphState
from app.schemas.agent_io import AgentResult
from app.observability import record_current_failure, record_current_retry
from app.prompts.agent_catalog import format_agent_capabilities
from app.prompts.sufficiency import SUFFICIENCY_SYSTEM_PROMPT, SUFFICIENCY_USER_TEMPLATE
from app.schemas.orchestrator import ExtractedEntities
from app.schemas.sufficiency import SufficiencyVerdict
from app.services.observability import record_sufficiency_verdict
from app.utils.logger import logger, preview


class SufficiencyAgent(BaseAgent):
    async def check(self, state: GraphState) -> SufficiencyVerdict:
        system_prompt = SUFFICIENCY_SYSTEM_PROMPT.format_map(
            {
                "replan_count": state.get("replan_count", 0),
                "max_replans": settings.AGENT_MAX_REPLAN_LOOPS,
                "output_schema": schema_instructions(SufficiencyVerdict),
            }
        )
        user_prompt = SUFFICIENCY_USER_TEMPLATE.format_map(
            {
                "resolved_query": state.get("resolved_query", ""),
                "rm_message": state.get("user_message", ""),
                "context_block": format_metadata_block(state.get("metadata") or {}),
                "known_entities": format_entities(state.get("entities") or ExtractedEntities()),
                "plan_overview": format_plan(state.get("plan")),
                "agent_capabilities": format_agent_capabilities(state.get("agent_results") or {}),
                "refetch_history": format_refetch_instructions(state.get("refetch_history") or []),
                "evidence": "\n\n".join((state.get("evidence") or {}).values()) or "(no agent output)",
                "retrieval_issues": format_retrieval_issues(state.get("agent_results") or {}),
                "empty_lookups": format_empty_lookups(state.get("agent_results") or {}),
                "settled_with_rm": format_hitl_records(state.get("hitl_records") or []) or "(nothing asked)",
            }
        )
        logger.debug("[SUFF] user_prompt=%s", preview(user_prompt))
        try:
            verdict = await invoke_structured(
                self.llm,
                [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
                SufficiencyVerdict,
                label="sufficiency",
                max_attempts=settings.AGENT_STRUCTURED_OUTPUT_ATTEMPTS,
                on_retry=record_current_retry,  # why a reply was rejected, as an event on node.sufficiency_check
            )
        except Exception as exc:
            # Degrade instead of failing the turn: the final agent still answers only from the evidence.
            logger.warning(
                "[SUFF] check_failed replans=%s evidence_agents=%s; passing the evidence on unverified",
                state.get("replan_count", 0), list((state.get("evidence") or {}).keys()), exc_info=True,
            )
            verdict = unverified_verdict()
            record_sufficiency_verdict(verdict, state.get("replan_count", 0), unverified=True)
            record_current_failure(
                exc, where="sufficiency check could not run; evidence passed on unverified", kind="fallback"
            )
            return verdict
        verdict = drop_failure_replans(verdict, state.get("agent_results") or {})
        verdict = enforce_replan_budget(verdict, state.get("replan_count", 0))
        record_sufficiency_verdict(verdict, state.get("replan_count", 0))
        logger.info(
            "[SUFF] verdict=%s replans=%s/%s inadequate=%s grounding_issues=%s conflicts=%s guardrail_issues=%s "
            "refetch=%s data_gaps=%s ask_rm=%s reasoning=%s",
            verdict.verdict, state.get("replan_count", 0), settings.AGENT_MAX_REPLAN_LOOPS,
            [item.agent for item in verdict.assessments if not item.adequate], len(verdict.grounding_issues),
            len(verdict.conflicts), len(verdict.guardrail_issues),
            [f"{item.agent}: {item.missing_information}" for item in verdict.refetch_instructions],
            len(verdict.data_gaps), bool(verdict.human_question), preview(verdict.reasoning),
        )
        return verdict


UNVERIFIED_REASONING = (
    "The evidence check could not run, so the evidence is passed on unverified: state only what it "
    "directly supports, cite it, and say plainly what is missing."
)


def unverified_verdict() -> SufficiencyVerdict:
    """Safe default when the check itself cannot run: no replan, no question, evidence flagged as unchecked."""
    return SufficiencyVerdict(verdict=VERDICT_SUFFICIENT, reasoning=UNVERIFIED_REASONING)


def is_unverified(verdict: SufficiencyVerdict | None) -> bool:
    """True for the stand-in verdict of a check that could not run (it failed or ran out of time)."""
    return verdict is not None and verdict.reasoning == UNVERIFIED_REASONING


def drop_failure_replans(verdict: SufficiencyVerdict, results: dict[str, AgentResult]) -> SufficiencyVerdict:
    """A failed lookup is reported, not retried: a re-fetch aimed at an agent that retrieved nothing because its calls
    or the agent itself failed (timeout, unavailable, rejected) becomes a data gap. With nothing left to re-fetch the
    verdict becomes partial, so the turn moves on to the answer, which says what is missing.
    """
    if verdict.verdict != VERDICT_REPLAN:
        return verdict
    failed = {agent for agent, result in results.items() if result.status == AGENT_STATUS_ERROR}
    dropped = [item for item in verdict.refetch_instructions if item.agent in failed]
    if not dropped:
        return verdict
    kept = [item for item in verdict.refetch_instructions if item.agent not in failed]
    gaps = [*verdict.data_gaps, *(f"{item.missing_information} (could not be retrieved right now)" for item in dropped)]
    logger.warning(
        "[SUFF] failure_replan_dropped agents=%s still_replanned=%s; failed lookups are reported as data gaps",
        [item.agent for item in dropped], [item.agent for item in kept],
    )
    update: dict = {"refetch_instructions": kept, "data_gaps": gaps}
    if not kept:
        update["verdict"] = VERDICT_PARTIAL
    return verdict.model_copy(update=update)


def enforce_replan_budget(verdict: SufficiencyVerdict, replan_count: int) -> SufficiencyVerdict:
    """With no re-fetch attempts left, a replan becomes partial so the final answer discloses the gaps."""
    if verdict.verdict != VERDICT_REPLAN or replan_count < settings.AGENT_MAX_REPLAN_LOOPS:
        return verdict
    logger.warning(
        "[SUFF] replan_budget_exhausted replans=%s/%s; downgrading replan to partial with %s gap(s)",
        replan_count, settings.AGENT_MAX_REPLAN_LOOPS, len(verdict.refetch_instructions) + len(verdict.data_gaps),
    )
    gaps = [*verdict.data_gaps, *(item.missing_information for item in verdict.refetch_instructions)]
    return verdict.model_copy(update={"verdict": VERDICT_PARTIAL, "data_gaps": gaps, "refetch_instructions": []})
