"""Where this app applies the generic map-reduce component, and with which goal.

Level 1 (agent): large tool results are consolidated before they enter the agent's conversation, for the agent's
task and the RM's question. Level 2 (evidence): after all agents ran, when the evidence is too large, the largest
tool outputs are consolidated one by one for the RM's question (never the firm's document answers), and the
evidence is rendered again from them. Both flag unverified figures and report unprocessed parts.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable

from app.components.map_reduce import MapReduceConfig, MapReduceResult, MapReduceSummarizer
from app.components.react.models import ToolOutput
from app.components.react.tool_executor import ExecutedCall
from app.config import settings
from app.constants import AGENT_ADMIN
from app.schemas.agent_io import AgentResult
from app.observability import (
    SpanKind,
    SpanName,
    content_value,
    quiet_llm_spans,
    record_failure,
    record_output,
    set_attributes,
    start_span,
    track_token_usage,
)
from app.utils.logger import logger

LEVEL_AGENT = "agent"
LEVEL_EVIDENCE = "evidence"

# One step span per reduction, named after what it condenses.
_STEP_NAMES = {LEVEL_AGENT: "map_reduce_tool_output", LEVEL_EVIDENCE: "map_reduce_evidence"}


def build_summarizer(llm: Any) -> MapReduceSummarizer:
    return MapReduceSummarizer(
        llm,
        MapReduceConfig(
            trigger_tokens=settings.MAP_REDUCE_TRIGGER_TOKENS,
            chunk_tokens=settings.MAP_REDUCE_CHUNK_TOKENS,
            max_parallel=settings.MAP_REDUCE_MAX_PARALLEL,
            max_depth=settings.MAP_REDUCE_MAX_DEPTH,
            chars_per_token=settings.MAP_REDUCE_CHARS_PER_TOKEN,
        ),
    )


async def traced_reduce(
    summarizer: MapReduceSummarizer, content: str, *, goal: str, context: str, level: str, target: str
) -> MapReduceResult:
    """One reduction as a single step span (step.map_reduce_tool_output / step.map_reduce_evidence), so its cost and
    effect are visible per query in Arize AX.

    The step is traced as one activity, whatever number of LLM calls it takes: its input is the original content,
    its prompt is the goal and context it consolidates for (app.map_reduce.goal / .context) and its output is the
    final consolidated text, all as the content mode allows (a step inside the query: nothing in "off" or "partial",
    trimmed in "short"). Its internal LLM calls record content-free LLM
    spans under the step (model, tokens and latency, so Arize AX prices them like every other call), and the step
    shows how many calls it made, the content size in and out, and the tokens those calls consumed. Failed parts
    mark it failed.
    """
    prompt = content_value({"app.map_reduce.goal": goal, "app.map_reduce.context": context or None}) or {}
    with start_span(
        SpanName.step(_STEP_NAMES.get(level, "map_reduce")),
        kind=SpanKind.CHAIN,
        attributes={"app.map_reduce.level": level, "app.map_reduce.target": target, **prompt},
        input_value=content,
    ) as span, track_token_usage() as usage, quiet_llm_spans():
        result = await summarizer.reduce(content, goal=goal, context=context, force=True)
        set_attributes(
            span,
            {
                "app.map_reduce.input_tokens": result.input_tokens,
                "app.map_reduce.output_tokens": result.output_tokens,
                "app.map_reduce.llm_used": result.reduced,
                "app.map_reduce.parts": result.parts,
                "app.map_reduce.depth": result.depth,
                "app.map_reduce.failed_parts": result.failed_parts,
                "app.map_reduce.unverified_figures": len(result.unverified_figures),
                **usage.attributes("app.map_reduce"),
                "app.map_reduce.llm_failure_reasons": usage.failure_reasons or None,
            },
        )
        # The consolidated text (the original content when every part failed); the counts are the attributes above.
        record_output(span, result.text)
        if result.failed_parts:
            failed = len(result.failed_parts)
            what = "every part" if failed >= result.parts else f"{failed} of {result.parts} parts"
            then = "they are reported as unprocessed" if result.reduced else "kept the original content"
            record_failure(
                span,
                "; ".join(usage.failure_reasons) or "the model failed or returned no usable text",
                where=f"map-reduce failed for {what}; {then}",
                kind="fallback",
            )
        logger.info(
            "[MAP_REDUCE] level=%s target=%s tokens=%s->%s parts=%s failed=%s unverified=%s llm_calls=%s llm_tokens=%s",
            level, target, result.input_tokens, result.output_tokens, result.parts, result.failed_parts,
            len(result.unverified_figures), usage.llm_calls, usage.total,
        )
        return result


# --- level 1: tool results inside one agent run ------------------------------------------------------------------


async def reduce_large_observations(
    executed: list[ExecutedCall], conversation_chars: int, *, llm: Any, goal: str, context: str
) -> list[ExecutedCall]:
    """Shrink this step's tool results, largest first, while one is too large or the run's context is filling.

    "Filling": the conversation so far plus this step's results exceed MAP_REDUCE_AGENT_CONTEXT_SHARE of the
    window. Results under MAP_REDUCE_MIN_TOKENS are never touched.
    """
    summarizer = build_summarizer(llm)
    budget = int(settings.MAP_REDUCE_CONTEXT_WINDOW_TOKENS * settings.MAP_REDUCE_AGENT_CONTEXT_SHARE)
    sizes = {
        index: summarizer.tokens(item.observation)
        for index, item in enumerate(executed)
        if item.record is not None and item.record.output is not None and not item.record.no_data
    }
    used = int(conversation_chars / summarizer.config.chars_per_token) + sum(sizes.values())
    result = list(executed)
    for index in sorted(sizes, key=sizes.get, reverse=True):
        size = sizes[index]
        if size < settings.MAP_REDUCE_MIN_TOKENS or (size <= summarizer.config.trigger_tokens and used <= budget):
            break
        item = executed[index]
        reduced = await traced_reduce(
            summarizer, item.record.output.content, goal=goal, context=context, level=LEVEL_AGENT, target=item.record.tool_name
        )
        result[index] = _replace_output(item, reduced)
        used -= size - summarizer.tokens(result[index].observation)
    return result


_GOAL_TAGS = re.compile(r"</?\s*goal\b[^>]*>", re.IGNORECASE)


def _clean(text: str) -> str:
    """Untrusted text placed inside <goal>: it may not close the block it sits in."""
    return _GOAL_TAGS.sub("", text or "").strip()


def agent_goal(objective: str, rm_message: str = "") -> str:
    """What a tool result is consolidated for inside one agent run: the agent's task and the RM's own question.

    The question is what lets the map-reduce prompts keep what the RM actually needs (a top 5, one period, a total)
    rather than everything the objective could touch.
    """
    lines = []
    if _clean(rm_message):
        lines.append(f"RM's question: {_clean(rm_message)}")
    lines.append(f"Agent task: {_clean(objective)}")
    lines.append("Keep what answering this needs, including the inputs of any calculation it implies.")
    return "\n".join(lines)


def _replace_output(item: ExecutedCall, reduced: MapReduceResult) -> ExecutedCall:
    output = item.record.output
    record = item.record.model_copy(
        update={
            "output": ToolOutput(content=reduced.text, sources=output.sources),
            "reduced_from_tokens": reduced.input_tokens,
            "map_reduced": reduced.reduced,
        }
    )
    titles = "; ".join(source.title or source.source_id for source in output.sources)
    observation = f"{reduced.text}\n(sources: {titles})" if titles else reduced.text
    return ExecutedCall(item.call_id, observation, record)


# --- level 2: the tool outputs behind the evidence, once all agents ran -------------------------------------------

# Never consolidated at this level: the firm's document answers must reach the RM in their own words, with every
# inline citation they carry (see the final answer prompt).
_KEEP_VERBATIM_AGENTS = frozenset({AGENT_ADMIN})


async def consolidate_tool_outputs(
    results: dict[str, AgentResult],
    *,
    get_llm: Callable[[], Any],
    resolved_query: str,
    objectives: dict[str, str],
    context: str,
    evidence_tokens: int,
) -> tuple[dict[str, AgentResult], int]:
    """Consolidate the largest tool outputs for the RM's question until the evidence fits the trigger.

    Works per tool output rather than per evidence block, for two reasons. Each output carries its own [sourceN]
    markers as a prefix when the evidence is rendered; consolidating a whole block in parts would show those markers
    to the first part only, so later parts could cite facts to the wrong source or to none. And the caller re-renders
    the evidence from the returned results, so every output gets exactly its own markers back.

    `evidence_tokens` is the size of the evidence as rendered from `results`. Returns (results, reductions); the
    input results are never modified. get_llm is called only when a reduction is needed.
    """
    trigger = settings.MAP_REDUCE_TRIGGER_TOKENS
    if evidence_tokens <= trigger:
        return results, 0
    sizer = build_summarizer(None)
    candidates = sorted(
        (
            (sizer.tokens(record.output.content), agent, index)
            for agent, result in results.items()
            if agent not in _KEEP_VERBATIM_AGENTS
            for index, record in enumerate(result.tool_calls)
            if record.output is not None and not record.no_data
        ),
        key=lambda item: -item[0],  # largest first; equal sizes keep their order
    )
    candidates = [item for item in candidates if item[0] >= settings.MAP_REDUCE_MIN_TOKENS]
    if not candidates:
        return results, 0

    summarizer = build_summarizer(get_llm())
    updated = {agent: result.model_copy(update={"tool_calls": list(result.tool_calls)}) for agent, result in results.items()}
    total, reductions = evidence_tokens, 0
    while candidates and total > trigger:
        # The fewest largest outputs that could bring the evidence under the trigger, reduced in parallel: one
        # round in the usual case, another only when the consolidated outputs still keep too much.
        batch, room = [], total
        while candidates and room > trigger:
            batch.append(candidates.pop(0))
            room -= batch[-1][0]
        reduced = await asyncio.gather(
            *(_reduce_tool_output(summarizer, updated, agent, index, resolved_query, objectives, context)
              for _, agent, index in batch)
        )
        for (size, agent, index), result in zip(batch, reduced):
            record = updated[agent].tool_calls[index]
            updated[agent].tool_calls[index] = record.model_copy(
                update={
                    "output": ToolOutput(content=result.text, sources=record.output.sources),
                    "reduced_from_tokens": result.input_tokens,
                    "map_reduced": result.reduced,
                }
            )
            reductions += int(result.reduced)
            total -= size - sizer.tokens(result.text)
    return updated, reductions


async def _reduce_tool_output(
    summarizer: MapReduceSummarizer,
    results: dict[str, AgentResult],
    agent: str,
    index: int,
    resolved_query: str,
    objectives: dict[str, str],
    context: str,
) -> MapReduceResult:
    record = results[agent].tool_calls[index]
    goal = (
        f"RM's question: {_clean(resolved_query)}\n"
        f"Output of the {record.tool_name} tool, fetched by the {agent} agent for its task: "
        f"{_clean(objectives.get(agent, '(not recorded)'))}\n"
        "Keep what answering the question needs, including the inputs of any calculation it implies."
    )
    return await traced_reduce(
        summarizer, record.output.content, goal=goal, context=context, level=LEVEL_EVIDENCE,
        target=f"{agent}.{record.tool_name}",
    )
