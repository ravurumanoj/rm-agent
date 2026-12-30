"""This app's wiring of app.observability: config from settings and the RM-specific signals it records.

Generic tracing/logging lives in app.observability (portable); this module only knows about this app's
settings, graph state, decisions and quality signals.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from opentelemetry import trace
from opentelemetry.trace import Span

from app.components.react.models import ToolCallRecord
from app.config import settings
from app.constants import (
    AGENT_STATUS_ERROR,
    AI_CALCULATED_MARKER,
    AI_GENERATED_MARKER,
    INTENT_OUT_OF_SCOPE,
    INTENT_UNSAFE,
    OUTCOME_DEGRADED,
    VERDICT_PARTIAL,
)
from app.observability import (
    BACKEND_ARIZE,
    BACKEND_OTLP,
    Attr,
    ObservabilityConfig,
    get_audit_logger,
    query_token_usage,
    record_failure,
    record_output,
    record_tool_result,
    set_attributes,
    setup_observability,
)
from app.observability import shutdown_observability as _shutdown_observability
from app.services.citations import readable_answer

_LOCAL_HOSTS = {"127.0.0.1", "localhost"}
_CITATION_MARKER = re.compile(r"\[(?:source)?\d+\]|<sup>\s*\d+\s*</sup>", re.IGNORECASE)
_CITATION_AFTER_SENTENCE = re.compile(
    rf"([.!?])[ \t]*((?:(?:{_CITATION_MARKER.pattern})[ \t]*)+)", re.IGNORECASE
)
_HEADING_OR_RULE = re.compile(r"^\s*(#|>?\s*$|-{3,})")
_TABLE_RULE = re.compile(r"^\s*\|[\s|:-]*$")  # the |---|---| line under a table's header row
_LABEL_ONLY = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?\*\*[^*]+\*\*:?\s*$")  # "**Heading**", "- **Label:**"


# --- setup ---------------------------------------------------------------------------------------------------


def observability_config() -> ObservabilityConfig:
    """ARIZE_LOCAL_MODE=true: local Phoenix over OTLP. false: Arize AX with space id and API key."""
    local = settings.ARIZE_LOCAL_MODE
    return ObservabilityConfig(
        enabled=settings.ARIZE_ENABLED,
        service_name=settings.APP_NAME,
        service_version=settings.VERSION,
        project_name=settings.ARIZE_PROJECT_NAME,
        backend=BACKEND_OTLP if local else BACKEND_ARIZE,
        endpoint=settings.ARIZE_OTLP_ENDPOINT if local else _arize_endpoint(),
        space_id=settings.ARIZE_SPACE_ID.strip(),
        api_key=settings.ARIZE_API_KEY.strip(),
        certificate_file=settings.SSL_CA_CERT_PATH.strip(),
        content_mode=settings.ARIZE_CAPTURE_MESSAGE_CONTENT,
        # Optional setting: a config that does not define it keeps the default trim width of short mode.
        content_edge_chars=getattr(settings, "ARIZE_CONTENT_EDGE_CHARS", 200),
        llm_provider_label=settings.ARIZE_LLM_PROVIDER.strip(),
        tiktoken_estimates=settings.ARIZE_TIKTOKEN_ESTIMATE,
        instrument_langchain=settings.ARIZE_LANGCHAIN_AUTO_INSTRUMENT,
    )


def configure_observability() -> None:
    setup_observability(observability_config())


def shutdown_observability() -> None:
    _shutdown_observability()


def _arize_endpoint() -> str:
    """The deployed endpoint; a local ARIZE_OTLP_ENDPOINT is never sent to Arize (empty = Arize default)."""
    endpoint = settings.ARIZE_DEPLOYED_OTLP_ENDPOINT.strip() or settings.ARIZE_OTLP_ENDPOINT.strip()
    return "" if (urlparse(endpoint).hostname or "") in _LOCAL_HOSTS else endpoint


# --- agent decisions -----------------------------------------------------------------------------------------


def record_routing_decision(phase: str, decision: Any, span: Span | None = None) -> None:
    """What the orchestrator decided: phase, intent, planned agents and execution mode (default: current span)."""
    plan = getattr(decision, "plan", None)
    set_attributes(
        span or trace.get_current_span(),
        {
            Attr.DECISION_PHASE: phase,
            Attr.DECISION_INTENT: decision.intent,
            Attr.DECISION_AGENTS: list(plan.agents) if plan else [],
            Attr.DECISION_EXECUTION_MODE: plan.mode if plan else None,
        },
    )


def record_sufficiency_verdict(
    verdict: Any, replan_count: int, span: Span | None = None, *, unverified: bool = False
) -> None:
    """The sufficiency check's verdict and issue counts (default: current span). unverified: the check could not
    run and the evidence was passed on unchecked, recorded as "unverified" rather than as the stand-in verdict."""
    set_attributes(
        span or trace.get_current_span(),
        {
            Attr.SUFFICIENCY_VERDICT: "unverified" if unverified else verdict.verdict,
            Attr.REPLAN_COUNT: replan_count,
            "app.sufficiency.grounding_issue_count": len(verdict.grounding_issues),
            "app.sufficiency.guardrail_issue_count": len(verdict.guardrail_issues),
            "app.sufficiency.data_gap_count": len(verdict.data_gaps),
        },
    )


def record_tool_call(span: Span, record: ToolCallRecord) -> None:
    """Map one ReAct/external tool call record onto its TOOL span: the call's own latency (retries included) and the
    agent step it ran in; calls with the same step number ran in parallel."""
    set_attributes(span, {"app.tool.latency_ms": record.duration_ms, "app.tool.step": record.iteration})
    record_tool_result(
        span,
        output=record.output.content if record.output else None,
        error=record.error,
        error_kind=record.error_kind,
        attempts=record.attempts,
        no_data=record.no_data,
    )


def agent_span_input(task: Any) -> str:
    """An agent span's input: its objective, plus the extra instruction that explains a repeated (re-fetch) attempt."""
    if not task.extra_instruction:
        return task.objective
    return f"{task.objective}\n\nExtra instruction (attempt {task.attempt}):\n{task.extra_instruction}"


def record_agent_result(
    span: Span, result: Any, *, exc: BaseException | None = None, tool_latency_ms: int | None = None
) -> None:
    """An agent's outcome on its AGENT span: what it hands on to the graph as output (status, findings, sources)
    plus counts. A failed result (status error or an agent-level error) marks the span failed with the reason.

    Latency is never added up across calls. The agent span's own duration is the agent's wall-clock time;
    app.agent.tool_latency_ms (measured by the caller, left out when not given) is the wall-clock time it spent
    waiting on tool calls, so three parallel 20 s calls count 20 s, not 60 s. Each tool span keeps its own latency.
    """
    failed = [record for record in result.tool_calls if not record.succeeded]
    set_attributes(
        span,
        {
            Attr.STATUS: result.status,
            "app.agent.terminated_reason": result.terminated_reason,
            "app.agent.iterations": result.iterations,
            "app.agent.tool_call_count": len(result.tool_calls),
            "app.agent.tool_failure_count": len(failed),
            "app.agent.source_count": len(result.sources),
            "app.agent.tool_latency_ms": tool_latency_ms,
        },
    )
    output = {
        "status": result.status,
        "summary": result.summary,
        "sources": [source.title or source.source_id for source in result.sources],
        "failed_tools": [f"{record.tool_name}: {record.error}" for record in failed],
        "error": result.error,
    }
    record_output(span, {key: value for key, value in output.items() if value}, readable=True)
    if exc is None and result.status != AGENT_STATUS_ERROR and not result.error:
        return
    reason = exc or result.error or "; ".join(output["failed_tools"]) or "no result"
    record_failure(span, reason, where=f"agent {result.agent} failed (status {result.status})", kind="agent_error")


# --- which model answered ----------------------------------------------------------------------------------


def answering_model(final_state: dict[str, Any] | None = None) -> str:
    """The model to record for this turn, for the audit row and the checkpoint row.

    The RM's own choice when they made one (payload.modelChoice, carried in the state as requested_model), and
    otherwise the model that actually answered: the first one that completed an LLM call in this query, taken
    from the query's token totals. Those two are the same model on almost every turn, and where they differ the
    RM's choice is the one the record should show.

    "" only when the RM chose nothing and no LLM call completed — a turn that broke before it reached a model.
    """
    requested = str((final_state or {}).get("requested_model") or "")
    if requested:
        return requested
    usage = query_token_usage()
    return usage.model if usage else ""


# --- query outcome, quality signals and audit -------------------------------------------------------------------


def citation_coverage(answer: str) -> float | None:
    """Share of the answer's statements that carry at least one citation marker.

    Statements are sentences, list items and table data rows: the units the answer prompt cites. Not counted, as
    the prompt leaves them uncited: headings, bold label lines, lead-ins ending in ':', table header rows and
    values marked as calculated (AI_GENERATED_MARKER, AI_CALCULATED_MARKER) with no source marker.
    """
    # Keep trailing citations with their sentence when splitting; never change the delivered answer.
    lines = _CITATION_AFTER_SENTENCE.sub(r" \2\1 ", answer).splitlines()
    statements: list[str] = []
    for index, line in enumerate(lines):
        if line.lstrip().startswith("|"):
            header = index + 1 < len(lines) and _TABLE_RULE.match(lines[index + 1])
            if not (header or _TABLE_RULE.match(line)):
                statements.append(line)
            continue
        if _HEADING_OR_RULE.match(line) or (_LABEL_ONLY.match(line) and not _CITATION_MARKER.search(line)):
            continue
        statements += [
            part for part in re.split(r"(?<=[.!?])\s+", line.strip()) if len(part) > 20 and not part.endswith(":")
        ]
    counted = [
        part for part in statements
        if _CITATION_MARKER.search(part) or (AI_GENERATED_MARKER not in part and AI_CALCULATED_MARKER not in part)
    ]
    if not counted:
        return None
    return round(sum(bool(_CITATION_MARKER.search(part)) for part in counted) / len(counted), 3)


def query_signals(final_state: dict[str, Any]) -> dict[str, Any]:
    """Outcome, reliability and quality signals of one query, as span attributes and audit fields."""
    decision = final_state.get("decision")
    verdict = final_state.get("sufficiency")
    results = (final_state.get("agent_results") or {}).values()
    records = [record for result in results for record in result.tool_calls]
    intent = getattr(decision, "intent", None)
    answer = final_state.get("final_output", "")
    return {
        Attr.OUTCOME: final_state.get("outcome", ""),
        Attr.PARTIAL_ANSWER: bool(
            final_state.get("outcome") == OUTCOME_DEGRADED or (verdict is not None and verdict.verdict == VERDICT_PARTIAL)
        ),
        Attr.DECISION_INTENT: intent,
        Attr.DECISION_AGENTS: list(final_state["plan"].agents) if final_state.get("plan") else [],
        Attr.REPLAN_COUNT: final_state.get("replan_count", 0),
        Attr.TOOL_CALL_COUNT: len(records),
        Attr.TOOL_FAILURE_COUNT: sum(not record.succeeded for record in records),
        Attr.RETRY_COUNT: sum(max(0, record.attempts - 1) for record in records),
        Attr.MAP_REDUCE_COUNT: sum(record.map_reduced for record in records)
        + int(final_state.get("evidence_map_reductions") or 0),
        Attr.CITATION_COUNT: len(final_state.get("citations") or []),
        Attr.CITATION_COVERAGE: citation_coverage(answer),
        Attr.GUARDRAIL_TRIGGERED: intent == INTENT_UNSAFE or bool(verdict is not None and verdict.guardrail_issues),
        Attr.OUT_OF_SCOPE: intent == INTENT_OUT_OF_SCOPE,
    }


def record_query_outcome(final_state: dict[str, Any], span: Span | None = None) -> dict[str, Any]:
    """Outcome signals and the reply as output on the query's root span (default: current span)."""
    span = span or trace.get_current_span()
    signals = query_signals(final_state)
    set_attributes(span, signals)
    # The reply as the RM reads it: numbered citations with their titles and links, not bare [sourceN] markers.
    record_output(span, readable_answer(final_state.get("final_output", ""), final_state.get("citations")))
    return signals


def audit_query(*, question: str, final_state: dict[str, Any], signals: dict[str, Any]) -> None:
    """One compliance audit record per query (separate log stream; restricted index in ELK)."""
    get_audit_logger().info(
        "query_completed",
        extra={
            "question": question,
            "answer": final_state.get("final_output", ""),
            "cited_sources": [
                {"title": item.get("title"), "uri": item.get("uri"), "source_id": item.get("content_id")}
                for item in final_state.get("citations") or []
            ],
            "node_trace": final_state.get("node_trace", []),
            **{key.removeprefix("app."): value for key, value in signals.items()},
        },
    )
