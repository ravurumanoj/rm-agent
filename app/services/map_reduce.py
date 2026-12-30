"""Where this app applies the generic map-reduce component, and with which goal.

Three checks, each on what the one before it left, so nothing large is carried any further than it has to be:

* Levels 1 and 1.5 (reduce_large_observations): as each step's results come back, a result too large on its own,
  accumulated results above the trigger, or results that would fill the agent's share of the context window are
  consolidated before the next reasoning or summary call. The results that need it are consolidated together.
  Each is traced as step.map_reduce_tool_output when one result is too large or the context is filling, and as
  step.map_reduce_agent_output when only the combined size is over the trigger (the names dashboards filter on).
  consolidate_agent_outputs remains available for callers with an already-built agent result.
* Level 2, the merged evidence (consolidate_tool_outputs): once every agent has run, the largest tool outputs
  are consolidated for the RM's question (never the firm's document answers) until the evidence fits, and the
  evidence is rendered again from them.

Every level consolidates whole tool outputs, one output per reduction, so each keeps its own [sourceN] markers.
All of them flag unverified figures and report unprocessed parts.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable

from app.components.map_reduce import MapReduceConfig, MapReduceResult, MapReduceSummarizer
from app.components.react.models import ToolOutput
from app.components.react.tool_executor import ExecutedCall
from app.config import settings
from app.constants import AGENT_ADMIN, MAP_REDUCE_BUDGET_RESERVE_SECONDS, MAP_REDUCE_DEFAULT_PARALLEL
from app.schemas.agent_io import AgentResult
from app.utils.timeouts import remaining_seconds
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

LEVEL_AGENT = "agent"  # one tool result, inside the agent's loop
LEVEL_AGENT_TOTAL = "agent_total"  # one agent's results together, when only their combined size is over the trigger
LEVEL_EVIDENCE = "evidence"  # the merged evidence of every agent

# One step span per reduction, named after what it condenses.
_STEP_NAMES = {
    LEVEL_AGENT: "map_reduce_tool_output",
    LEVEL_AGENT_TOTAL: "map_reduce_agent_output",
    LEVEL_EVIDENCE: "map_reduce_evidence",
}


def max_parallel() -> int:
    """Calls one reduction may have in flight: what the deployment configured, else the app's own default.

    MAP_REDUCE_MAX_PARALLEL is only consulted when it was actually set (in .env or the environment). Left unset,
    the app uses MAP_REDUCE_DEFAULT_PARALLEL, which is higher than that field's own default: the old value was
    chosen when every blocking call shared one thread pool of five or six, where raising the number only moved
    the queue somewhere else. A deployment that sets the value still decides, in either direction.
    """
    if "MAP_REDUCE_MAX_PARALLEL" in settings.model_fields_set:
        return settings.MAP_REDUCE_MAX_PARALLEL
    return MAP_REDUCE_DEFAULT_PARALLEL


def build_summarizer(llm: Any) -> MapReduceSummarizer:
    return MapReduceSummarizer(
        llm,
        MapReduceConfig(
            trigger_tokens=settings.MAP_REDUCE_TRIGGER_TOKENS,
            chunk_tokens=settings.MAP_REDUCE_CHUNK_TOKENS,
            max_parallel=max_parallel(),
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
    # What is left of the node's own deadline, less a reserve to finish up in. Spending the lot would mean being
    # cancelled mid-call, and a cancelled map-reduce returns nothing at all: every extract already paid for is
    # lost, and the step falls back to the raw content it was called to condense.
    budget = remaining_seconds(reserve=MAP_REDUCE_BUDGET_RESERVE_SECONDS)
    with start_span(
        SpanName.step(_STEP_NAMES.get(level, "map_reduce")),
        kind=SpanKind.CHAIN,
        attributes={"app.map_reduce.level": level, "app.map_reduce.target": target, **prompt},
        input_value=content,
        # A node of the agent graph, like the tool calls next to it, so a reduction shows up where it happened.
        graph_node=_STEP_NAMES.get(level, "map_reduce"),
    ) as span, track_token_usage() as usage, quiet_llm_spans():
        result = await summarizer.reduce(
            content, goal=goal, context=context, force=True, budget_seconds=budget
        )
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
    executed: list[ExecutedCall],
    conversation_chars: int,
    *,
    llm: Any,
    goal: str,
    context: str,
    reduce_targets: Callable[..., Awaitable[dict[int, MapReduceResult]]] | None = None,
) -> list[ExecutedCall]:
    """Shrink accumulated tool results before reasoning, while one or their total is too large.

    "Filling": the conversation plus accumulated results exceed MAP_REDUCE_AGENT_CONTEXT_SHARE of the
    window. Results under MAP_REDUCE_MIN_TOKENS are never touched.

    The results that need it are chosen first and then consolidated together, not one after another: a step that
    brings back three large results is the normal case, and reducing them in turn made the agent wait for the sum
    of three map-reduces when they could have run at once.

    reduce_targets(executed, targets, candidates, map_reduce), when given, condenses results instead (the JSON agent,
    app/services/json_agent_reducer.py): it is asked once even when no result is too large, may also take the other
    candidates (results not condensed yet), calls map_reduce(index, level) for any target it leaves, and returns
    {index: result}.
    """
    summarizer = build_summarizer(llm)

    def map_reduce(index: int, level: str) -> Awaitable[MapReduceResult]:
        return traced_reduce(
            summarizer, executed[index].record.output.content, goal=goal, context=context,
            level=level, target=executed[index].record.tool_name,
        )

    budget = int(settings.MAP_REDUCE_CONTEXT_WINDOW_TOKENS * settings.MAP_REDUCE_AGENT_CONTEXT_SHARE)
    sizes = {
        index: summarizer.tokens(item.observation)
        for index, item in enumerate(executed)
        if item.record is not None and item.record.output is not None and not item.record.no_data
    }
    used = int(conversation_chars / summarizer.config.chars_per_token) + sum(sizes.values())
    total = sum(sizes.values())

    result = list(executed)
    asked = False  # the hook is asked once even with no target: it may run on every step (JSON_AGENT_TRIGGER)
    while sizes:
        targets: list[tuple[int, str]] = []
        room, total_room = used, total
        for index in sorted(sizes, key=sizes.__getitem__, reverse=True):
            size = sizes[index]
            if size < settings.MAP_REDUCE_MIN_TOKENS or (
                size <= summarizer.config.trigger_tokens
                and room <= budget
                and total_room <= summarizer.config.trigger_tokens
            ):
                break
            too_large = size > summarizer.config.trigger_tokens or room > budget
            targets.append((index, LEVEL_AGENT if too_large else LEVEL_AGENT_TOTAL))
            room -= size
            total_room -= size
        if not targets and (reduce_targets is None or asked):
            break
        asked = True
        if targets:
            logger.info(
                "[MAP_REDUCE] level=agent step_results=%s consolidating=%s tokens=%s budget=%s json_agent=%s",
                len(sizes), [executed[index].record.tool_name for index, _ in targets], used, budget,
                reduce_targets is not None,
            )
        if reduce_targets is not None:
            reduced = await reduce_targets(executed, targets, list(sizes), map_reduce)
        else:
            outcomes = await asyncio.gather(*(map_reduce(index, level) for index, level in targets))
            reduced = {index: outcome for (index, _), outcome in zip(targets, outcomes)}
        if not reduced:
            break
        for index, outcome in reduced.items():
            result[index] = _replace_output(executed[index], outcome)
            saved = sizes.pop(index) - summarizer.tokens(result[index].observation)
            used -= saved
            total -= saved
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
            # access_validation is carried over: it is the source's report on what it refused, and condensing
            # the text must not lose it (app/services/access_review.py acts on it).
            "output": ToolOutput(
                content=reduced.text, sources=output.sources, access_validation=output.access_validation
            ),
            "reduced_from_tokens": item.record.reduced_from_tokens or reduced.input_tokens,
            "map_reduced": item.record.map_reduced or reduced.reduced,
        }
    )
    titles = "; ".join(source.title or source.source_id for source in output.sources)
    source_line = f"\n(sources: {titles})" if titles else ""
    # Keep a note appended after the tool's own text, such as the RM's access decision (app/services/access_review.py).
    base = output.content + source_line
    note = item.observation[len(base):] if item.observation.startswith(base) else ""
    return ExecutedCall(item.call_id, reduced.text + source_line + note, record)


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
    level: str = LEVEL_EVIDENCE,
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
            *(_reduce_tool_output(summarizer, updated, agent, index, resolved_query, objectives, context, level)
              for _, agent, index in batch)
        )
        for (size, agent, index), result in zip(batch, reduced):
            record = updated[agent].tool_calls[index]
            updated[agent].tool_calls[index] = record.model_copy(
                update={
                    # access_validation is carried over for the same reason as at level 1: it is the source's
                    # own report of what it refused this user, and condensing the text must not lose it from
                    # the record (it is what the audit trail shows for a partly refused call).
                    "output": ToolOutput(
                        content=result.text,
                        sources=record.output.sources,
                        access_validation=record.output.access_validation,
                    ),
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
    level: str = LEVEL_EVIDENCE,
) -> MapReduceResult:
    record = results[agent].tool_calls[index]
    goal = (
        f"RM's question: {_clean(resolved_query)}\n"
        f"Output of the {record.tool_name} tool, fetched by the {agent} agent for its task: "
        f"{_clean(objectives.get(agent, '(not recorded)'))}\n"
        "Keep what answering the question needs, including the inputs of any calculation it implies."
    )
    return await traced_reduce(
        summarizer, record.output.content, goal=goal, context=context, level=level,
        target=f"{agent}.{record.tool_name}",
    )


# --- level 1.5: one agent's own results, as soon as its run is over -----------------------------------------


def agent_output_tokens(result: AgentResult) -> int:
    """How much this agent's tool results come to together, the figure level 1.5 decides on."""
    sizer = build_summarizer(None)
    return sum(
        sizer.tokens(record.output.content)
        for record in result.tool_calls
        if record.output is not None and not record.no_data
    )


async def consolidate_agent_outputs(
    result: AgentResult,
    *,
    llm: Any,
    resolved_query: str,
    objective: str,
    context: str,
) -> tuple[AgentResult, int]:
    """Consolidate one agent's results, once its run is over, if together they are over the trigger.

    The ReAct loop now checks accumulated results before reasoning. This helper remains available for callers
    with an already-built AgentResult and applies the same per-agent threshold without changing that result.

    Returns (result, reductions); the input result is never modified. Never raises — a failed consolidation
    leaves the results as they are and the evidence step still has its own go at them.
    """
    tokens = agent_output_tokens(result)
    if tokens <= settings.MAP_REDUCE_TRIGGER_TOKENS:
        logger.debug(
            "[MAP_REDUCE] level=agent_total agent=%s tokens=%s trigger=%s; nothing to consolidate",
            result.agent, tokens, settings.MAP_REDUCE_TRIGGER_TOKENS,
        )
        return result, 0
    try:
        updated, reductions = await consolidate_tool_outputs(
            {result.agent: result},
            get_llm=lambda: llm,
            resolved_query=resolved_query,
            objectives={result.agent: objective},
            context=context,
            evidence_tokens=tokens,
            level=LEVEL_AGENT_TOTAL,
        )
    except Exception as exc:
        logger.warning(
            "[MAP_REDUCE] level=agent_total agent=%s failed error=%s: %s; the results are passed on as they are",
            result.agent, type(exc).__name__, exc,
        )
        return result, 0
    consolidated = updated.get(result.agent, result)
    logger.info(
        "[MAP_REDUCE] level=agent_total agent=%s tokens=%s->%s reductions=%s",
        result.agent, tokens, agent_output_tokens(consolidated), reductions,
    )
    return consolidated, reductions
