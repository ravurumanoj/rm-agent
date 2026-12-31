"""The JSON agent in place of map-reduce for the portfolio agent's large tool results.

reduce_with_json_agent is the portfolio agent's reduce_observations (app/components/react/runner.py) when
JSON_AGENT_ENABLED is on, instead of map-reduce's reduce_large_observations. After each step's tool calls it gives
the results that are too large to the JSON agent (app/tools/json_tool) whole, never cut into chunks: the agent reads
the raw JSON with its own tools and works every figure out in Python. Its answer replaces those results, so the
agent's next step, its summary and every later node read it.

In Arize it is the one map-reduce step it replaces (step.map_reduce_*, app.map_reduce.json_agent_used): the data in
as its input, the analysis out as its output, counts as its attributes. Its own LLM and tool calls record no spans -
their tokens still count toward the step - so the trace stays one step rather than a run inside a run. The
step-by-step detail goes to the app log instead ([JSON_AGENT_*], JSON_AGENT_VERBOSE).

Map-reduce runs only for a large result that is not JSON, or one the JSON agent fails on completely
(JSON_AGENT_FALLBACK_TO_MAP_REDUCE). Switches: JSON_AGENT_ENABLED (app/config.py), JSON_AGENT_TRIGGER and
JSON_AGENT_INPUT_MODE (app/constants.py). The agent's own settings, its prompt and the log detail are below.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from app.agents.formatting import format_entities
from app.components.llm_call_context import llm_call
from app.components.map_reduce import MapReduceResult
from app.components.map_reduce.chunking import estimate_tokens
from app.components.react.tool_executor import ExecutedCall
from app.components.resilience import ErrorKind, classify_error, status_code_of
from app.config import settings
from app.constants import (
    AI_CALCULATED_EVIDENCE_LABEL,
    JSON_AGENT_FALLBACK_TO_MAP_REDUCE,
    JSON_AGENT_INPUT_MODE,
    JSON_AGENT_INPUT_MODE_PER_TOOL,
    JSON_AGENT_TRIGGER,
    JSON_AGENT_TRIGGER_ALWAYS,
    SOURCE_REF_TOKEN,
)
from app.observability import (
    SpanKind,
    SpanName,
    no_llm_spans,
    record_failure,
    record_output,
    set_attributes,
    start_span,
    track_token_usage,
)
from app.schemas.agent_io import AgentTask
from app.services.map_reduce import (
    _STEP_NAMES,
    LEVEL_AGENT,
    LEVEL_AGENT_TOTAL,
    _replace_output,
    agent_goal,
    build_summarizer,
    traced_reduce,
)
from app.tools.json_tool import json_agent_data
from app.tools.json_tool.json_agent_core import (
    _WRITTEN_NUMBER_RE,
    JsonAgent,
    JsonAgentConfig,
    JsonAgentResult,
    _is_calendar,
    _is_one_of,
    _written_value,
)
from app.tools.json_tool.json_agent_llm import CallableAdapter, LlmError, RateLimiter, from_langchain, to_langchain
from app.utils.datetime_utils import current_datetime_line, utc_now
from app.utils.logger import logger, preview
from app.utils.timeouts import remaining_seconds

# --- settings of the JSON agent (every field is described in JsonAgentConfig, app/tools/json_tool/json_agent_data.py)
JSON_AGENT_CONFIG = JsonAgentConfig(
    # LLM turns spent looking at the data. The run stops sooner once it has the answer; this is the backstop that
    # keeps a run from spending every second on tool turns and leaving none to write the answer.
    max_iterations=20,
    # Seconds kept back, inside the run's own limit, for writing the final answer - the step that turns everything
    # it found into the text the next steps read. The agent's default (20% of the limit, at most 60s) left a
    # detailed answer unwritten: the run ended with "I could not finish the answer" and nothing was passed on.
    # It is capped at half the run's limit, so a short run still spends half its time working.
    finish_reserve_seconds=150.0,
    max_parallel_tool_calls=5,  # Python tool calls run together from one reply
    max_tool_result_tokens=6000,  # a larger tool result is paged, never cut silently
    answer_style="detailed",  # "brief" is faster; "detailed" gives the final answer more to work with
    # The run's working context. Kept high so its history is not split into chunks and condensed (the agent's own
    # map-reduce) unless it really nears the model's window.
    context_budget_tokens=90_000,
    compaction_trigger_tokens=80_000,
    max_tool_errors_total=6,  # tool errors before the answer is forced
    llm_retries=5,  # retries of each LLM call on a temporary error (timeout, 429, 5xx)
    max_concurrent_llm_calls=5,  # LLM calls in flight at once, over all runs of one reduction
    requests_per_minute=100_000,  # per-minute limits effectively off: the provider's own limits apply
    tokens_per_minute=100_000_000,
    drop_null_fields=False,  # True removes keys whose value is null before the run (smaller results)
    exclude_fields=[],  # keys removed before the run, e.g. ["_links", "meta"]
)
JSON_AGENT_MODE = "single"  # one agent per run; "auto" lets it split the work across sub-agents (more calls and time)
JSON_AGENT_MAX_PARALLEL_RUNS = 5  # per_tool input mode: runs at the same time
# Longest one run may take. The real limit is usually the portfolio_agent node's own deadline less the reserve
# below, so raise NODE_TIMEOUT_OVERRIDES["portfolio_agent"] to give the agent more time, not only this.
JSON_AGENT_MAX_SECONDS = 600.0
JSON_AGENT_MIN_SECONDS = 30.0  # with less time left than this the run is not started (see the fallback switch)
# Kept back from the node's deadline for the portfolio agent's own next LLM call after the run: its next step or its
# summary, which reads the JSON agent's answer. Too little here and that call times out, and the answer is never used.
JSON_AGENT_RESERVE_SECONDS = 150.0
# True: each run's steps, tool calls, LLM calls, errors, warnings and citations go to the app log as [JSON_AGENT_*]
# lines. The agent's own verbose printout goes to the console, never to the app log, so it is not used.
JSON_AGENT_VERBOSE = True
# tiktoken fetches its vocabulary over the network on first use and blocks where there is none (why the app's own
# use of it is opt-in). Off: the agent sizes its budgets at about 4 characters a token.
JSON_AGENT_USE_TIKTOKEN = False

if not JSON_AGENT_USE_TIKTOKEN:
    json_agent_data._ENCODER_TRIED = True  # the agent's own flag: no encoder is looked for, so nothing is downloaded

# --- what each run is asked -------------------------------------------------------------------------------------
# The run's question. The agent's own system prompt carries the same time too (its block B11).
JSON_AGENT_QUESTION_TEMPLATE = """\
RM's message: {rm_message}
Task: {objective}
Portfolio IDs expected: {portfolio_ids}
Current date and time: {current_datetime}

The datasets are the raw responses of the portfolio tools called for this task:
{datasets}

From these datasets alone, answer the task and the RM's message for every portfolio ID expected."""

# Added to the agent's system prompt, under "Instructions from the caller".
JSON_AGENT_INSTRUCTIONS = """\
- These datasets are all the data there is. Answer everything they support in one pass, then call final_answer: \
do not keep searching for data they do not hold, and do not repeat a search that found nothing.
- When something asked for is not in the data (a portfolio ID, a period, a field), say so in one plain line, list \
it under unavailable, and answer the rest. A partial answer is expected here, not a failure.
- Cover every portfolio ID on its own and keep each figure with its portfolio ID, as-of date and currency. The \
currency of a figure is the data's effectiveCurrency value, never a default currency field.
- Write for a relationship manager: name every field in plain business words ("unrealised profit", never \
unrealized_pnl or unrealizedPnl), and never show raw field names, dataset names, paths or result ids.
- Facts and what they mean only: no investment advice, recommendations or suitability views."""

# What replaces a condensed result; the later prompts read its labels (app/prompts/final_agent.py).
_RESULT_HEADER = (
    "Analysis of the raw {tools} data for this task. Figures marked " + AI_CALCULATED_EVIDENCE_LABEL
    + " were worked out exactly from that data by a data tool."
)
_COMBINED_POINTER = "Analysed with the other large results of this step: see the analysis in the {tool} result."

_CALCULATED_NOTE = "AI-calculated"  # how the agent's citations mark a figure its data tools worked out
# The agent's reply when no LLM call could write an answer: raw tool results, nothing for the RM (json_agent_core).
_NO_ANSWER_PREFIX = "I could not finish the answer"
_FIGURE_RE = re.compile(rf"({_WRITTEN_NUMBER_RE.pattern})(%?)", re.IGNORECASE)
_HOW_SUFFIX_RE = re.compile(r"\s*\([a-z_]+, [RD]\d+\)$")  # the "(aggregate, R3)" a citation note ends with


async def reduce_with_json_agent(
    executed: list[ExecutedCall], conversation_chars: int, *, task: AgentTask, llm: Any
) -> list[ExecutedCall]:
    """The portfolio agent's reduce_observations with JSON_AGENT_ENABLED on, in place of reduce_large_observations.

    Called after each step's tool calls with every result so far, in the same order; returns them with the large
    ones replaced by the JSON agent's answer. When it runs and on what: JSON_AGENT_TRIGGER and JSON_AGENT_INPUT_MODE.
    A result condensed once (by either) is never condensed again.
    """
    sizes = {index: _tokens(item.observation) for index, item in enumerate(executed) if _has_data(item)}
    fresh = [index for index in sizes if not executed[index].record.map_reduced]
    large = _too_large(sizes, fresh, conversation_chars)
    always = JSON_AGENT_TRIGGER == JSON_AGENT_TRIGGER_ALWAYS
    if not large and not (always and fresh):
        return executed
    data = {index: _json_of(executed[index]) for index in fresh}
    # per_tool on size: one run per large result. Otherwise every fresh result, large and small.
    chosen = large if JSON_AGENT_INPUT_MODE == JSON_AGENT_INPUT_MODE_PER_TOOL and not always else fresh
    ready = sorted(index for index in chosen if data[index] is not None)  # data order, for a combined run
    runs = [[index] for index in ready] if JSON_AGENT_INPUT_MODE == JSON_AGENT_INPUT_MODE_PER_TOOL else [ready]
    runs = [group for group in runs if group]
    logger.info(
        "[JSON_AGENT] triggered by=%s input_mode=%s runs=%s large=%s large_not_json=%s",
        "size" if large else "always", JSON_AGENT_INPUT_MODE, [_tool_names(executed, group) for group in runs],
        _tool_names(executed, large), _tool_names(executed, [index for index in large if data[index] is None]),
    )
    cfg = JSON_AGENT_CONFIG
    limiter = RateLimiter(cfg.requests_per_minute, cfg.tokens_per_minute, cfg.max_concurrent_llm_calls)
    slots = asyncio.Semaphore(JSON_AGENT_MAX_PARALLEL_RUNS)

    async def run(group: list[int]) -> dict[int, MapReduceResult]:
        async with slots:
            return await _reduce(task, llm, limiter, executed, group, data, large)

    done: dict[int, MapReduceResult] = {}
    for answered in await asyncio.gather(*(run(group) for group in runs)):
        done.update(answered)
    # Map-reduce only where the JSON agent could not help: a large result that is not JSON, or whose run failed.
    left = [
        index for index in large
        if index not in done and (data[index] is None or JSON_AGENT_FALLBACK_TO_MAP_REDUCE)
    ]
    if left:
        done.update(await _map_reduce(task, llm, executed, left))
    result = list(executed)
    for index, outcome in done.items():
        result[index] = _replace_output(executed[index], outcome)
    if done:  # what the agent's next step, its summary and the later nodes now read in place of the raw results
        logger.info(
            "[JSON_AGENT] passed_on tools=%s chars=%s",
            _tool_names(result, sorted(done)), [len(result[index].observation) for index in sorted(done)],
        )
    return result


def _has_data(item: ExecutedCall) -> bool:
    return item.record is not None and item.record.output is not None and not item.record.no_data


def _tool_names(items: list[ExecutedCall], indices: list[int]) -> list[str]:
    return [items[index].record.tool_name for index in indices]


def _too_large(sizes: dict[int, int], fresh: list[int], conversation_chars: int) -> list[int]:
    """The fresh results too large to keep as they are: map-reduce's own size check, so both start at the same point.

    Largest first, until the rest fit: each one and all of them together under MAP_REDUCE_TRIGGER_TOKENS, and the
    conversation within MAP_REDUCE_AGENT_CONTEXT_SHARE of the window. Under MAP_REDUCE_MIN_TOKENS none is taken.
    """
    trigger = settings.MAP_REDUCE_TRIGGER_TOKENS
    budget = int(settings.MAP_REDUCE_CONTEXT_WINDOW_TOKENS * settings.MAP_REDUCE_AGENT_CONTEXT_SHARE)
    used = int(conversation_chars / settings.MAP_REDUCE_CHARS_PER_TOKEN) + sum(sizes.values())
    total = sum(sizes[index] for index in fresh)
    large: list[int] = []
    for index in sorted(fresh, key=sizes.__getitem__, reverse=True):
        size = sizes[index]
        if size < settings.MAP_REDUCE_MIN_TOKENS or (size <= trigger and used <= budget and total <= trigger):
            break
        large.append(index)
        used -= size
        total -= size
    return large


async def _map_reduce(
    task: AgentTask, llm: Any, executed: list[ExecutedCall], indices: list[int]
) -> dict[int, MapReduceResult]:
    """General map-reduce for the large results the JSON agent could not take, traced and logged as usual."""
    summarizer = build_summarizer(llm)
    goal, context = agent_goal(task.objective, task.rm_message), format_entities(task.entities)
    logger.info("[JSON_AGENT] map_reduce_fallback tools=%s", _tool_names(executed, indices))
    outcomes = await asyncio.gather(
        *(
            traced_reduce(
                summarizer, executed[index].record.output.content, goal=goal, context=context,
                level=LEVEL_AGENT, target=executed[index].record.tool_name,
            )
            for index in indices
        )
    )
    return dict(zip(indices, outcomes))


async def _reduce(
    task: AgentTask,
    llm: Any,
    limiter: RateLimiter,
    executed: list[ExecutedCall],
    group: list[int],
    data: dict[int, Any],
    large: list[int],
) -> dict[int, MapReduceResult]:
    """One JSON agent run over the results in group; {} when it gives no answer. Never raises."""
    records = [executed[index].record for index in group]
    target = "+".join(record.tool_name for record in records)
    seconds = _seconds_for_run()
    if seconds < JSON_AGENT_MIN_SECONDS:
        logger.warning(
            "[JSON_AGENT] skipped target=%s seconds_left=%.0f min_seconds=%.0f (raise the portfolio_agent node timeout)",
            target, seconds, JSON_AGENT_MIN_SECONDS,
        )
        return {}
    level = LEVEL_AGENT if set(group) & set(large) else LEVEL_AGENT_TOTAL
    try:
        return await _traced_run(task, llm, limiter, group, records, [data[index] for index in group], seconds, level)
    except Exception as exc:  # the step span already recorded it
        logger.warning(
            "[JSON_AGENT] run_failed target=%s error=%s: %s", target, type(exc).__name__, exc, exc_info=True
        )
        return {}


async def _traced_run(
    task: AgentTask,
    llm: Any,
    limiter: RateLimiter,
    group: list[int],
    records: list[Any],
    data: list[Any],
    seconds: float,
    level: str,
) -> dict[int, MapReduceResult]:
    """One run as the map-reduce step it replaces (same span name, plus app.map_reduce.json_agent*), with its LLM
    calls (prompts and replies) and its tool calls (arguments and results) as spans under it."""
    names = _dataset_names(records)
    target = "+".join(record.tool_name for record in records)
    step = _STEP_NAMES.get(level, "map_reduce")
    now = utc_now()  # one time for the run, sent with the question and to every LLM call
    question = _question(task, names, records, now)
    started = time.monotonic()
    logger.info(
        "[JSON_AGENT] started target=%s level=%s input_mode=%s datasets=%s seconds=%.0f",
        target, level, JSON_AGENT_INPUT_MODE, names, seconds,
    )
    with start_span(
        SpanName.step(step),
        kind=SpanKind.CHAIN,
        attributes={
            "app.map_reduce.level": level,
            "app.map_reduce.target": target,
            "app.map_reduce.json_agent_used": True,
            "app.map_reduce.json_agent.trigger": JSON_AGENT_TRIGGER,
            "app.map_reduce.json_agent.input_mode": JSON_AGENT_INPUT_MODE,
        },
        # The step's input is the data it was given, as any map-reduce step records it; the question and the
        # agent's own prompts are not traced.
        input_value="\n\n".join(
            f"### {name}\n{record.output.content}" for name, record in zip(names, records)
        ),
        graph_node=step,
    ) as span, track_token_usage() as usage, no_llm_spans():
        agent = JsonAgent(
            CallableAdapter(_router_llm(llm), model="llm_router"),
            datasets=dict(zip(names, data)),
            config=JSON_AGENT_CONFIG.model_copy(update={"timeout_seconds": seconds}),
            limiter=limiter,
            name=target,
            mode=JSON_AGENT_MODE,
            instructions=JSON_AGENT_INSTRUCTIONS,
        )
        with llm_call(f"map_reduce.json_agent.{target}"):
            result = await agent.arun(question, now=now)
        answered = _answered(result)
        calculated = sum(item.note.startswith(_CALCULATED_NOTE) for item in result.citations)
        unverified = _unverified(result)
        text = _evidence_text(result, records) if answered else ""
        set_attributes(
            span,
            {
                # Size of the data in and of the analysis out; usage.attributes adds the LLM token counts.
                "app.map_reduce.input_tokens": sum(_tokens(record.output.content) for record in records),
                "app.map_reduce.output_tokens": _tokens(text) if answered else None,
                "app.map_reduce.parts": len(records),
                "app.map_reduce.llm_used": result.usage.llm_calls.total > 0,
                # Did it answer, and if not, what stopped it.
                "app.map_reduce.json_agent.answered": answered,
                "app.map_reduce.json_agent.status": result.status,
                "app.map_reduce.json_agent.stopped_reason": result.stopped_reason,
                # Calls and errors.
                "app.map_reduce.json_agent.llm_retries": _retries(result),
                "app.map_reduce.json_agent.tool_call_count": result.usage.tool_calls.total,
                "app.map_reduce.json_agent.tool_call_failed_count": result.usage.tool_calls.failed,
                "app.map_reduce.json_agent.error_count": len(result.debug.errors),
                "app.map_reduce.json_agent.last_error": _last_error(result),
                # Citations: the figures it reports, split into worked out by a tool and returned by none.
                "app.map_reduce.json_agent.citation_count": len(result.citations),
                "app.map_reduce.json_agent.ai_calculated_figures": calculated,
                "app.map_reduce.json_agent.unverified_figures": len(unverified),
                **usage.attributes("app.map_reduce"),
            },
        )
        _log_run(level, target, result, usage, answered, calculated, len(unverified), started)
        if not answered:
            # Nothing is passed on from this run, so say what stopped it and what to change. Nearly always time:
            # the run used its seconds on tool turns and had none left to write the answer.
            logger.warning(
                "[JSON_AGENT] no_answer target=%s %s | had %.0fs for the whole run and %.0fs of that reserved for "
                "the answer, used %.0fs over %s step(s) | raise NODE_TIMEOUT_OVERRIDES['portfolio_agent'], or lower "
                "JSON_AGENT_CONFIG.max_iterations | what it had written: %s",
                target, _why(result), seconds, min(JSON_AGENT_CONFIG.finish_reserve_seconds or 0, seconds / 2),
                time.monotonic() - started, result.usage.iterations, preview(result.response),
            )
            record_failure(span, _why(result), where=f"the JSON agent gave no answer for {target}", kind="fallback")
            return {}
        record_output(span, text)
    return _placed(group, records, text)


def _router_llm(llm: Any) -> Callable[..., Awaitable[dict]]:
    """The app's LLM router as the agent's LLM (a CallableAdapter function).

    Every call takes the usual route - model chain with fallback, call timeout, LLM span, token totals - named
    ...map_reduce.json_agent.<tools>.call_N. to_langchain also writes tool calls and results into the message text,
    so a provider that passes on only role and content (Unique) still shows the model its own history.
    """
    numbers = itertools.count(1)
    bound: Any = None

    async def call(messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None) -> dict:
        # response_format is not sent: not every model behind the router accepts it, and the agent asks for JSON in
        # words and reads the reply leniently.
        nonlocal bound
        if tools and bound is None:
            bound = llm.bind_tools(tools)  # once per run: its tool list never changes
        model = bound if tools else llm
        history = to_langchain(messages)
        with llm_call(f"call_{next(numbers)}"):
            try:
                reply = await model.ainvoke(history, **({"tool_choice": tool_choice} if tool_choice else {}))
            except Exception as exc:
                if not tool_choice or classify_error(exc) != ErrorKind.NON_RETRYABLE:
                    raise _llm_error(exc) from exc
                # A model that refuses a forced tool choice is asked again without it: the prompt still asks for
                # final_answer, and the agent accepts a plain-text answer as well.
                logger.warning(
                    "[JSON_AGENT] tool_choice_refused error=%s: %s; asking again without it", type(exc).__name__, exc
                )
                try:
                    reply = await model.ainvoke(history)
                except Exception as retry_exc:
                    raise _llm_error(retry_exc) from retry_exc
        return from_langchain(reply)

    return call


def _llm_error(exc: Exception) -> LlmError:
    """Temporary errors (timeout, 429, 5xx) are retried by the agent, llm_retries times; the rest end its run."""
    return LlmError(
        f"{type(exc).__name__}: {exc}",
        temporary=classify_error(exc) == ErrorKind.RETRYABLE,
        status=status_code_of(exc),
    )


def _seconds_for_run() -> float:
    """The run's time limit: what the node's deadline leaves, less JSON_AGENT_RESERVE_SECONDS, capped."""
    left = remaining_seconds(reserve=JSON_AGENT_RESERVE_SECONDS)
    return JSON_AGENT_MAX_SECONDS if left is None else min(JSON_AGENT_MAX_SECONDS, left)


def _json_of(item: ExecutedCall) -> Any:
    """The result's data when it is a JSON object or array; None leaves it to map-reduce."""
    try:
        data = json.loads(item.record.output.content)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, (dict, list)) and data else None


def _dataset_names(records: list[Any]) -> list[str]:
    """One dataset per result, named after its tool; a tool called twice gets _2, _3."""
    names: list[str] = []
    for record in records:
        name, number = record.tool_name, 2
        while name in names:
            name, number = f"{record.tool_name}_{number}", number + 1
        names.append(name)
    return names


def _question(task: AgentTask, names: list[str], records: list[Any], now: datetime) -> str:
    datasets = []
    for name, record in zip(names, records):
        arguments = json.dumps(record.arguments, ensure_ascii=False, default=str)
        datasets.append(f"- {name}: {record.tool_name} called with {arguments[:300]}")
    return JSON_AGENT_QUESTION_TEMPLATE.format(
        rm_message=task.rm_message.strip() or "(not given)",
        objective=" ".join(part for part in (task.objective, task.extra_instruction) if part),
        portfolio_ids=", ".join(task.entities.portfolio_ids) or "(none given)",
        current_datetime=current_datetime_line(now),
        datasets="\n".join(datasets),
    )


def _answered(result: JsonAgentResult) -> bool:
    """A real answer: written by the model, not refused for its input nor rebuilt from raw tool results."""
    return (
        bool(result.answer)
        and result.status != "invalid_input"
        and not result.response.startswith(_NO_ANSWER_PREFIX)
    )


def _unverified(result: JsonAgentResult) -> list[str]:
    """Figures in the answer that no data tool returned (the agent's other citations)."""
    return [value for item in result.citations if not item.note.startswith(_CALCULATED_NOTE) for value in item.values]


def _why(result: JsonAgentResult) -> str:
    return f"status {result.status}, stopped by {result.stopped_reason}: {_last_error(result) or result.response[:300]}"


def _last_error(result: JsonAgentResult) -> str | None:
    """The run's last error, for the span and the log: a technical message, never client data."""
    errors = result.debug.errors
    return f"{errors[-1].type}: {errors[-1].message[:300]}" if errors else None


def _retries(result: JsonAgentResult) -> int:
    return sum(1 for warning in result.debug.warnings if warning.get("code") == "llm_retry")


def _tokens(text: str) -> int:
    return estimate_tokens(text, settings.MAP_REDUCE_CHARS_PER_TOKEN)


def _evidence_text(result: JsonAgentResult, records: list[Any]) -> str:
    """The answer for the later steps: every figure a data tool worked out marked (AI calculated), how each was
    worked out, what the data did not hold, and the figures no tool returned (worded as map-reduce reports them).

    A combined answer also names the sources of every result in it, so each keeps its citation.
    """
    calculated = [item for item in result.citations if item.note.startswith(_CALCULATED_NOTE)]
    unverified = _unverified(result)
    sources = " ".join(
        SOURCE_REF_TOKEN.format(source_id=source.source_id)
        for record in records[:-1]
        for source in record.output.sources
    )
    lines = [f"Sources: {sources}"] if sources else []
    lines += [
        _RESULT_HEADER.format(tools=" and ".join(record.tool_name for record in records)),
        "",
        _mark_calculated(result.response, calculated),
    ]
    if calculated:
        lines += ["", f"How the figures marked {AI_CALCULATED_EVIDENCE_LABEL} were worked out:"]
        lines += [
            f"- {item.label}: {', '.join(item.values)} = {_HOW_SUFFIX_RE.sub('', item.note.split(': ', 1)[-1])}"
            for item in calculated
        ]
    missing = [item for item in (result.answer or {}).get("unavailable") or [] if isinstance(item, dict)]
    if missing:
        lines += ["", "Not available in the data:", *(f"- {item.get('what')}: {item.get('reason')}" for item in missing)]
    if unverified:
        lines += ["", "Unverified figures: not returned by any data tool; treat as unconfirmed: " + ", ".join(unverified)]
    return "\n".join(lines)


def _mark_calculated(text: str, calculated: list[Any]) -> str:
    """Write (AI calculated) after each figure of the answer that a data tool worked out.

    Figures are found and valued the way the agent's own citations find them, so "10.37 lakh" is marked for a tool's
    1,036,920 (rounding as written allowed, and a size written for a negative result). Years, days of dates and bare
    whole numbers up to 20 (ranks, row numbers) are left alone.
    """
    pool = {value for item in calculated for value in map(_written_value, item.values) if value is not None}
    if not pool:
        return text

    def mark(match: re.Match) -> str:
        written, percent = match.group(1), match.group(2)
        value = _written_value(written)
        if (
            value is None
            or _is_calendar(text, match.start(1), match.end(1), written)
            or (not percent and "." not in written and "," not in written and abs(value) <= 20)
            or not (_is_one_of(value, pool, written) or _is_one_of(-value, pool, written))
        ):
            return match.group(0)
        return f"{match.group(0)} {AI_CALCULATED_EVIDENCE_LABEL}"

    return _FIGURE_RE.sub(mark, text)


def _placed(group: list[int], records: list[Any], text: str) -> dict[int, MapReduceResult]:
    """The answer goes to the latest result; in a combined run the others point to it."""
    pointer = _COMBINED_POINTER.format(tool=records[-1].tool_name)
    placed: dict[int, MapReduceResult] = {}
    for position, (index, record) in enumerate(zip(group, records)):
        output = text if position == len(group) - 1 else pointer
        placed[index] = MapReduceResult(output, True, _tokens(record.output.content), _tokens(output))
    return placed


def _log_run(
    level: str,
    target: str,
    result: JsonAgentResult,
    usage: Any,
    answered: bool,
    calculated: int,
    unverified: int,
    started: float,
) -> None:
    """One [MAP_REDUCE] line per run (json_agent_used=true) and, with JSON_AGENT_VERBOSE, everything it did."""
    run = result.usage
    (logger.info if answered else logger.warning)(
        "[MAP_REDUCE] level=%s target=%s json_agent_used=true answered=%s status=%s stopped=%s verified=%s steps=%s "
        "llm_calls=%s llm_retries=%s llm_tokens_total=%s llm_tokens_output=%s tool_calls=%s tool_calls_failed=%s "
        "tool_calls_blocked=%s errors=%s warnings=%s ai_calculated=%s unverified=%s compactions=%s duration_ms=%s",
        level, target, answered, result.status, result.stopped_reason, result.verified, run.iterations,
        run.llm_calls.total, _retries(result), usage.total, usage.completion, run.tool_calls.total,
        run.tool_calls.failed, run.tool_calls.blocked_repeats, len(result.debug.errors), len(result.debug.warnings),
        calculated, unverified, run.context.compactions, int((time.monotonic() - started) * 1000),
    )
    if not JSON_AGENT_VERBOSE:
        return
    debug = result.debug
    logger.info(
        "[JSON_AGENT_RUN] target=%s now_utc=%s phases=%s overrides=%s datasets=%s",
        target, debug.now_utc, " -> ".join(phase.phase for phase in debug.phases), preview(debug.overrides),
        preview(debug.datasets),
    )
    for step in debug.steps:
        logger.info(
            "[JSON_AGENT_STEP] target=%s step=%s phase=%s thought=%s",
            target, step.iteration, step.phase, preview(step.llm_note or ""),
        )
        for call in step.tool_calls:
            logger.info(
                "[JSON_AGENT_TOOL] target=%s step=%s tool=%s status=%s ms=%s args=%s result=%s",
                target, step.iteration, call.get("name"), call.get("status"), call.get("ms"),
                preview(call.get("args")), preview(call.get("result_preview") or ""),
            )
    for call in run.per_call:
        logger.info(
            "[JSON_AGENT_LLM] target=%s call=%s purpose=%s prompt_tokens=%s completion_tokens=%s cached_tokens=%s "
            "tool_calls=%s ms=%.0f",
            target, call.n, call.purpose, call.prompt, call.completion, call.cached_prompt, call.tool_calls, call.ms,
        )
    for error in debug.errors:
        logger.warning(
            "[JSON_AGENT_ERROR] target=%s step=%s type=%s tool=%s code=%s message=%s hint=%s",
            target, error.iteration, error.type, error.tool, error.code, preview(error.message),
            preview(error.hint or ""),
        )
    for warning in debug.warnings:
        logger.info("[JSON_AGENT_WARNING] target=%s %s", target, preview(warning))
    for citation in result.citations:
        logger.info(
            "[JSON_AGENT_CITATION] target=%s label=%s values=%s note=%s",
            target, citation.label, citation.values, citation.note,
        )
    logger.info("[JSON_AGENT_ANSWER] target=%s answer=%s", target, preview(result.response))
