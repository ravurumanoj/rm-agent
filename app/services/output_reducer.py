"""Turns agent results into evidence text and numbered citation references.

The evidence is rendered in full. With map-reduce on, the largest tool outputs are first consolidated by the LLM
for the RM's question (app/services/map_reduce.py consolidate_tool_outputs); the per-source character cap is only
an overflow guard for evidence that still does not fit the later prompts (see build_evidence).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.components.map_reduce.chunking import estimate_tokens
from app.components.resilience import AUTH_REQUIRED, CIRCUIT_OPEN, ENTITLEMENT_DENIED, TIMED_OUT, ErrorKind
from app.config import settings
from app.constants import AGENT_DISPLAY_NAMES, AGENT_ORDER, SOURCE_REF_TOKEN
from app.schemas.agent_io import AgentResult
from app.schemas.citations import CitationChunk
from app.services.citations import SOURCE_REF_TOKEN_PATTERN, ReferenceManager, strip_source_ref_tokens
from app.utils.logger import logger


@dataclass
class ReducedEvidence:
    evidence: dict[str, str] = field(default_factory=dict)
    references: list[dict[str, Any]] = field(default_factory=list)
    # Each agent's own findings on their own, with the same [sourceN] markers as the evidence and never cut.
    # The evidence blocks are written for the later prompts; this is the text itself, for a path that delivers
    # one agent's answer as the turn's answer (app/graph/direct_answer.py).
    answers: dict[str, str] = field(default_factory=dict)


# How a failed call is labelled in the evidence, so the sufficiency check can tell what another round could fix.
_FAILURE_LABELS = {
    ErrorKind.RETRYABLE.value: "temporarily unavailable, retries exhausted",
    TIMED_OUT: "timed out, no answer in time",
    CIRCUIT_OPEN: "temporarily unavailable, service skipped",
    ErrorKind.NON_RETRYABLE.value: "rejected",
    AUTH_REQUIRED: "connector not connected",
    ENTITLEMENT_DENIED: "not available to this user",
}


def _truncate(text: str, limit: int) -> str:
    """Cut text at limit characters; a limit of 0 or less keeps it whole."""
    return text if limit <= 0 or len(text) <= limit else text[: limit - 3].rstrip() + "..."


def _apply_markers(text: str, token_markers: dict[str, str]) -> str:
    """Swap source tokens for their [sourceN] markers and drop tokens with no registered source."""
    for token, marker in token_markers.items():
        text = text.replace(token, marker)
    return strip_source_ref_tokens(text) if SOURCE_REF_TOKEN_PATTERN.search(text) else text


def evidence_budget_tokens() -> int:
    """How much evidence the later prompts (sufficiency check, final answer) can take: the same share of the context
    window the agents may fill (MAP_REDUCE_CONTEXT_WINDOW_TOKENS x MAP_REDUCE_AGENT_CONTEXT_SHARE)."""
    return int(settings.MAP_REDUCE_CONTEXT_WINDOW_TOKENS * settings.MAP_REDUCE_AGENT_CONTEXT_SHARE)


def build_evidence(results: dict[str, AgentResult]) -> ReducedEvidence:
    """The evidence for the later prompts: complete whenever it fits their budget.

    Only evidence over the budget falls back to the per-source cap (AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE), and then only
    for the agent blocks the cap actually shortens. That is the overflow guard for the paths with no LLM consolidation
    (map-reduce off, the reduce_outputs timeout fallback, the timeout salvage) and for a consolidation that failed.
    Both renderings register the same sources in the same order, so the markers and references are identical.
    """
    full = reduce_agent_results(results, truncate=False)
    size = sum(estimate_tokens(text, settings.MAP_REDUCE_CHARS_PER_TOKEN) for text in full.evidence.values())
    budget = evidence_budget_tokens()
    if size <= budget:
        return full
    capped = reduce_agent_results(results, truncate=True)
    logger.warning(
        "[REDUCE] evidence_over_budget tokens=%s budget=%s; oversized blocks fall back to the per-source cap "
        "(AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE)", size, budget,
    )
    evidence = {
        agent: capped.evidence[agent] if len(capped.evidence.get(agent, text)) < len(text) else text
        for agent, text in full.evidence.items()
    }
    # The answers stay whole: the cap exists to fit the later prompts, and a path that delivers an answer to
    # the RM instead of prompting with it has no such budget to keep.
    return ReducedEvidence(evidence=evidence, references=full.references, answers=full.answers)


def reduce_agent_results(results: dict[str, AgentResult], *, truncate: bool = True) -> ReducedEvidence:
    """Render every agent's results as evidence text, with stable [sourceN] markers.

    truncate=True cuts each tool output and agent summary at AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE, by position. The
    graph does not call this directly: it uses build_evidence, which applies that cut only when the evidence does not
    fit the later prompts.
    """
    manager = ReferenceManager(start_index=1)
    limit = settings.AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE if truncate else 0
    evidence: dict[str, str] = {}
    answers: dict[str, str] = {}

    for agent in sorted(results, key=AGENT_ORDER.index):
        result = results[agent]
        # Every source becomes a static chunk with a stable [sourceN] marker; tokens the tool placed in its text
        # (for example the CLM answer's citations) are swapped for those markers wherever the text appears.
        token_markers: dict[str, str] = {}
        tool_lines: list[str] = []
        tool_contents: list[str] = []
        failures: list[str] = []
        for record in result.tool_calls:
            if record.output is None:
                failures.append(f"- {record.tool_name} [{_FAILURE_LABELS.get(record.error_kind or '', 'failed')}]: {record.error}")
                continue
            if record.no_data:
                tool_lines.append(f"- ({record.tool_name}) no data: the call succeeded but the source returned nothing")
                continue
            try:
                registered = manager.register_chunks(
                    CitationChunk(
                        content_id=source.source_id,
                        text=source.snippet or record.output.content,
                        title=source.title,
                        uri=source.uri,
                        metadata={"agent": agent, "tool": record.tool_name, "source": source.source},
                    )
                    for source in record.output.sources
                )
                for source, ref in zip(record.output.sources, registered):
                    token_markers[SOURCE_REF_TOKEN.format(source_id=source.source_id)] = ref.marker
                content = _apply_markers(record.output.content, token_markers)
            except Exception:  # one malformed output must not lose the rest of the evidence
                logger.warning("[REDUCE] output_skipped agent=%s tool=%s", agent, record.tool_name, exc_info=True)
                failures.append(f"- {record.tool_name} [unreadable]: the output could not be processed and was skipped")
                continue
            tool_contents.append(content.strip())
            if limit > 0 and len(content) > limit:
                logger.warning(
                    "[REDUCE] evidence_truncated agent=%s tool=%s chars=%s limit=%s (AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE)",
                    agent, record.tool_name, len(content), limit,
                )
            tool_markers = " ".join(ref.marker for ref in registered)
            prefix = f"- {tool_markers} " if tool_markers else "- "
            tool_lines.append(f"{prefix}({record.tool_name}) {_truncate(content, limit)}")

        summary = _apply_markers(result.summary, token_markers).strip()
        answers[agent] = summary  # the findings as written, before the evidence block frames or cuts them
        # Single-call agents return the tool text as their findings; an agent stopped after its first step returns
        # every result of that step, so the findings are those same texts joined. Either way, printing them twice
        # doubles what the later prompts carry.
        if summary and tool_contents and (
            summary in tool_contents or all(content in summary for content in tool_contents)
        ):
            findings = "(same as the tool evidence below)"
        else:
            findings = _truncate(summary, limit) or "(none)"
        lines = [
            f"### {AGENT_DISPLAY_NAMES.get(agent, agent)} agent (status: {result.status}, attempt {result.attempt})",
            f"Agent findings: {findings}",
            "Tool evidence:",
            *(tool_lines or ["- (none)"]),
        ]
        if failures:
            lines.append("Failed calls:")
            lines.extend(failures)
        if result.error:
            lines.append(f"Agent error: {result.error}")
        evidence[agent] = "\n".join(lines)

    references = [
        {
            "source_number": ref.source_number,
            "marker": ref.marker,
            "content_id": ref.content_id,
            "title": ref.title,
            "snippet": ref.snippet,
            "uri": ref.uri,
            "metadata": ref.metadata,
        }
        for ref in manager.references
    ]
    return ReducedEvidence(evidence=evidence, references=references, answers=answers)
