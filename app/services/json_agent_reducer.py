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

try:  # the app's own JSON repair, as app/components/structured_output.py uses it (a declared dependency)
    from json_repair import repair_json
except ImportError:  # pragma: no cover - only where the dependency is not installed
    repair_json = None

from app.agents.formatting import format_entities
from app.components.llm_call_context import llm_call
from app.components.map_reduce import MapReduceResult
from app.components.map_reduce.chunking import estimate_tokens
from app.components.react.tool_executor import ExecutedCall
from app.components.resilience import ErrorKind, classify_error, retry_async, status_code_of
from app.config import settings
from app.constants import (
    AI_CALCULATED_EVIDENCE_LABEL,
    JSON_AGENT_FALLBACK_TO_MAP_REDUCE,
    JSON_AGENT_INPUT_MODE,
    JSON_AGENT_INPUT_MODE_PER_TOOL,
    JSON_AGENT_MAX_STEPS,
    JSON_AGENT_MIN_TOKENS,
    JSON_AGENT_SALVAGE_PARTIAL,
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
)
from app.tools.json_tool.json_agent_data import compact_json
from app.tools.json_tool.json_agent_llm import CallableAdapter, LlmError, RateLimiter, from_langchain, to_langchain
from app.utils.datetime_utils import current_datetime_line, utc_now
from app.utils.logger import logger, preview
from app.utils.timeouts import remaining_seconds

# --- settings of the JSON agent (every field is described in JsonAgentConfig, app/tools/json_tool/json_agent_data.py)
JSON_AGENT_CONFIG = JsonAgentConfig(
    # LLM turns spent looking at the data. The run stops sooner once it has the answer; this is the backstop that
    # keeps a run from spending every second on tool turns and leaving none to write the answer.
    max_iterations=20,
    # Seconds kept back, inside the run's own limit, for writing the final answer. None lets the agent scale it to
    # the budget it gets: a fifth of it, never under 20s or over 60s. A fixed number is capped at half the budget,
    # so on anything short it takes half the run - which, stacked on the reserve below, was what left the work
    # phase with a minute and an answer half written.
    finish_reserve_seconds=None,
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
# Kept back from the deadline for whatever the portfolio agent still has to do once this run is over.
# With JSON_AGENT_MAX_STEPS = 1 that is nothing: its analysis is the findings and the node ends there, so only a
# moment is needed to wrap up, and every second kept back beyond that is a second the run could have worked in.
# With more steps allowed the agent reasons again afterwards, and that call needs room.
JSON_AGENT_RESERVE_SECONDS = 15.0
JSON_AGENT_RESERVE_SECONDS_NEXT_STEP = 90.0
# True: each run's steps, tool calls, LLM calls, errors, warnings and citations go to the app log as [JSON_AGENT_*]
# lines. The agent's own verbose printout goes to the console, never to the app log, so it is not used.
JSON_AGENT_VERBOSE = True
# to_langchain can write each past tool call into the assistant text as "[tool_calls] [...]", for a provider that
# hands the model only role and content and drops the structured calls (the Unique SDK path). Off by default: an
# OpenAI-compatible client carries them itself, and seeing that line in its own history taught the model to write
# its next call as plain text instead of calling the tool - which cost whole runs. Turn it on only if the model
# stops seeing its own tool calls; the recovery below catches the leak either way.
JSON_AGENT_INLINE_TOOL_CALLS = False
# With less time than this left, the run is told to answer briefly: a detailed write-up would not be finished, and
# an unwritten answer is worth nothing. Slow tools earlier in the step are what usually leaves it this short.
JSON_AGENT_BRIEF_BELOW_SECONDS = 120.0
# Retries of one internal LLM call, on top of the router's own retries and its fallback to the next model, with
# exponential back-off and jitter. A run makes many calls, so without this one hiccup late in a long run loses
# everything it had gathered. Only retryable failures (timeout, 429, 5xx, connection) are retried; a rejected
# request is not, because repeating it cannot help. The agent then retries a temporary failure llm_retries times
# again, so a call has to fail steadily, not once, to end a run.
JSON_AGENT_LLM_RETRIES = 3
JSON_AGENT_RETRY_BASE_DELAY = 2.0
JSON_AGENT_RETRY_MAX_DELAY = 30.0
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
- These datasets are all the data there is and nothing more can be fetched. Work from them in one pass and then \
call final_answer; never repeat a search that found nothing.
- ALWAYS report what the data DOES hold, in full, before you say anything is missing. Summarise and analyse every \
part of the task the datasets can answer - per portfolio ID: the totals, the breakdown behind them, the largest \
and smallest items, what stands out, and the as-of date and currency they are on. Ending with little more than \
"the data does not contain this" while the datasets hold related figures is the one failure to avoid: the next \
step can only use what you report here.
- Read the task by meaning, not by wording. A field named differently, or one that has to be derived from two \
others, still answers it: look at what the schema actually holds, use the nearest fields that express what was \
asked, and say in one line which you used. Call something absent only after you have looked for the fields that \
carry the same meaning.
- Then, at the end and only then, list what the datasets genuinely do not hold - one short line each, also under \
`unavailable`. A partial answer with its gaps named is exactly what is wanted here.
- Cite the dataset behind every figure: write its name in square brackets straight after the figure or the \
sentence it belongs to, spelled exactly as the dataset is named above, for example [<dataset>]. Each becomes the \
citation the relationship manager sees, so a figure carrying the wrong dataset is a wrong citation. Cite the \
dataset the value was read from, and for a figure worked out from several, cite each of them.
- Report per portfolio ID wherever the data is held per portfolio. Where a result is one combined record for \
several IDs - often with the IDs joined in a single id field, such as "A|B|C" - that one figure is the combined \
figure for all of them: report it as such, say in one line that it covers those IDs together, and do not spend \
calls hunting for per-ID rows that are not in the data.
- Keep every figure with the ID or IDs it belongs to, its as-of date and its currency. The currency of a figure \
is the data's effectiveCurrency value, never a default currency field.
- Write for a relationship manager: name every field in plain business words ("unrealised profit", never \
unrealized_pnl or unrealizedPnl). Apart from the dataset citations above, never show raw field names, paths or \
result ids.
- Facts and what they mean only: no investment advice, recommendations or suitability views."""

# What replaces a condensed result; the later prompts read its labels (app/prompts/final_agent.py).
_RESULT_HEADER = (
    "Analysis of the data retrieved for this task. Figures marked " + AI_CALCULATED_EVIDENCE_LABEL
    + " were worked out from it exactly, by a data tool rather than by a model."
)
_COMBINED_POINTER = "This data was analysed together with the other results of this step; the analysis is with them."

# A run that stops before writing its answer still found figures: these are the tools whose results are worth
# carrying on. get_schema and search say where data is, not what it is, so they are left behind.
JSON_AGENT_VALUE_TOOLS = ("query_records", "aggregate", "join_records", "calculate", "get_values")
JSON_AGENT_COMPUTING_TOOLS = ("aggregate", "calculate")  # of those, the ones whose figures are worked out
JSON_AGENT_SALVAGE_MAX_CHARS = 12_000  # the whole salvaged block
JSON_AGENT_SALVAGE_RESULT_CHARS = 2_000  # one result inside it

_SALVAGE_HEADER = (
    "Partial analysis of the data retrieved for this task. These figures were worked out from it, but the analysis "
    "{reason} before it could be written up, so each line below is a raw result and not a summary. Use everything "
    "they cover to answer the question, and say in one plain sentence that the rest of this data could not be "
    "analysed. Figures marked " + AI_CALCULATED_EVIDENCE_LABEL + " were worked out by a tool. Everything to the "
    "left of each colon is internal - field and operation names, not words an RM uses - so read the figures from "
    "it and never show any of it, nor mention that a step was cut short."
)
# Why a run stopped, in words, for the line above.
_STOPPED_IN_WORDS = {
    # The agent reports a reply that called no tool as "final_answer" even when that reply said nothing usable.
    "final_answer": "broke off",
    "timeout": "ran out of time",
    "max_iterations": "used all of its steps",
    "error_limit": "had too many of its data calls fail",
    "no_progress": "stopped making progress",
    "llm_error": "lost the model call",
    "invalid_input": "could not read the data",
}

_CALCULATED_NOTE = "AI-calculated"  # how the agent's citations mark a figure its data tools worked out
# A tool call the model wrote as text instead of calling the tool: "[tool_calls] [{"name": ..., "arguments": ...}]".
_LEAKED_CALLS_RE = re.compile(r"\[tool_calls\]\s*(\[.*)", re.S)
# Text that is not an answer, however the agent labelled it: a leaked call, or the stand-in for an empty reply
# (json_agent_core._handle_plain_text takes the second plain-text reply of a run as the answer, whatever it says).
_NOT_AN_ANSWER = ("[tool_calls]", "The model returned an empty reply")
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
    # Too small to be worth a run, and small enough to pass on untouched. A result that is too large is run
    # whatever its size says, because leaving that one alone is not an option.
    small = [
        group for group in runs
        if not set(group) & set(large) and sum(sizes[index] for index in group) < JSON_AGENT_MIN_TOKENS
    ]
    for group in small:
        logger.info(
            "[JSON_AGENT] below_floor tools=%s tokens=%s min_tokens=%s; left exactly as they are",
            _tool_names(executed, group), sum(sizes[index] for index in group), JSON_AGENT_MIN_TOKENS,
        )
    runs = [group for group in runs if group not in small]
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
    seconds, reserve = _seconds_for_run()
    if seconds < JSON_AGENT_MIN_SECONDS:
        logger.warning(
            "[JSON_AGENT] skipped target=%s budget=%.0fs reserve=%.0fs min_seconds=%.0f | the node or turn deadline "
            "leaves too little: raise NODE_TIMEOUT_OVERRIDES['portfolio_agent'] and TURN_TIMEOUT_SECONDS",
            target, seconds, reserve, JSON_AGENT_MIN_SECONDS,
        )
        return {}
    level = LEVEL_AGENT if set(group) & set(large) else LEVEL_AGENT_TOTAL
    try:
        return await _traced_run(
            task, llm, limiter, group, records, [data[index] for index in group], seconds, reserve, level
        )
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
    reserve: float,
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
        "[JSON_AGENT] started target=%s level=%s input_mode=%s datasets=%s input_tokens=%s budget=%.0fs "
        "(reserve %.0fs for the rest of the node, of the budget about %.0fs goes on writing the answer) "
        "agent_max_iterations=%s",
        target, level, JSON_AGENT_INPUT_MODE, names, [_tokens(record.output.content) for record in records],
        seconds, reserve, _answer_reserve(seconds), JSON_AGENT_CONFIG.max_iterations,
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
            config=JSON_AGENT_CONFIG.model_copy(
                update={
                    "timeout_seconds": seconds,
                    # Too little time for a detailed write-up: a short one that arrives beats a long one that does not.
                    "answer_style": "brief" if seconds < JSON_AGENT_BRIEF_BELOW_SECONDS else JSON_AGENT_CONFIG.answer_style,
                }
            ),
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
        # Answered: its write-up. Not answered: the figures its data tools did return, so a run cut short still
        # hands something usable to the next node instead of nothing.
        text = _evidence_text(result, records, names) if answered else ""
        salvaged = "" if answered or not JSON_AGENT_SALVAGE_PARTIAL else _salvage(agent, result)
        set_attributes(
            span,
            {
                # Size of the data in and of the analysis out; usage.attributes adds the LLM token counts.
                "app.map_reduce.input_tokens": sum(_tokens(record.output.content) for record in records),
                "app.map_reduce.output_tokens": _tokens(text or salvaged) or None,
                "app.map_reduce.json_agent.salvaged": bool(salvaged),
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
        _log_run(level, target, result, usage, answered, calculated, len(unverified), started, seconds, salvaged)
        if not answered:
            record_failure(
                span, _why(result), kind="partial" if salvaged else "fallback",
                where=(
                    f"the JSON agent did not write its answer for {target}; the figures its tools returned are "
                    "passed on instead" if salvaged else f"the JSON agent gave no answer for {target}"
                ),
            )
            if not salvaged:
                return {}
            text = salvaged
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
        history = to_langchain(messages, inline_tool_calls=JSON_AGENT_INLINE_TOOL_CALLS)
        number = next(numbers)

        async def once() -> Any:
            return await model.ainvoke(history, **({"tool_choice": tool_choice} if tool_choice else {}))

        def again(attempt: int, error: BaseException, delay: float) -> None:
            logger.warning(
                "[JSON_AGENT] llm_retry call=%s attempt=%s in %.1fs error=%s: %s",
                number, attempt, delay, type(error).__name__, error,
            )

        with llm_call(f"call_{number}"):
            try:
                reply = await retry_async(
                    once,
                    max_retries=JSON_AGENT_LLM_RETRIES,
                    base_delay=JSON_AGENT_RETRY_BASE_DELAY,
                    max_delay=JSON_AGENT_RETRY_MAX_DELAY,
                    jitter_ratio=settings.RETRY_JITTER_RATIO,
                    label=f"json agent call {number}",
                    on_retry=again,
                )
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
        return _repair_tool_arguments(_recover_leaked_tool_calls(from_langchain(reply), number), number)

    return call


def _loads(text: str) -> Any:
    """Read JSON a model wrote, repairing the usual damage: a missing brace, an unclosed string, a stray comma.

    The same repair the rest of the app applies to structured output (app/components/structured_output.py).
    Without it a model that truncates its JSON costs a whole step and one of the run's six tool errors, and the
    step is spent telling it so.
    """
    try:
        return json.loads(text)
    except ValueError:
        pass
    if repair_json is None:
        return None
    try:
        repaired = repair_json(text, return_objects=True)
    except Exception:  # pragma: no cover - the repair itself should not fail the run
        return None
    return repaired if repaired not in ("", None) else None


def _repair_tool_arguments(payload: dict, number: int) -> dict:
    """Repair the arguments of a tool call the model wrote as broken JSON, rather than spend a step on the error.

    The agent refuses a call whose arguments do not parse, counts it against the error budget and asks the model
    to write them again. A truncated or mis-escaped string is almost always still readable, so it is read here.
    """
    for call in payload.get("tool_calls") or []:
        raw = call.get("arguments")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            json.loads(raw)
            continue  # already valid: left exactly as the model wrote it
        except ValueError:
            pass
        fixed = _loads(raw)
        if isinstance(fixed, dict):
            call["arguments"] = fixed
        logger.warning(
            "[JSON_AGENT] broken_arguments call=%s tool=%s %s | raw=%s",
            number, call.get("name"), "repaired" if isinstance(fixed, dict) else "could not be repaired",
            preview(raw),
        )
    return payload


def _recover_leaked_tool_calls(payload: dict, number: int) -> dict:
    """Read back a tool call the model wrote as text, and keep that text out of the conversation either way.

    Some models answer with "[tool_calls] [{"name": ..., "arguments": ...}]" in the message instead of calling the
    tool. Left alone the step does nothing, and the text goes into the history, where it teaches the model to do
    it again - and the agent takes the second such reply of a run as its final answer, which is how a whole run
    came back as that line of text.
    """
    text = payload.get("text") or ""
    if "[tool_calls]" not in text:
        return payload
    payload["text"] = _LEAKED_CALLS_RE.sub("", text).strip()
    if payload.get("tool_calls"):  # it called the tool as well: only the stray text had to go
        return payload
    match = _LEAKED_CALLS_RE.search(text)
    written = None
    if match:
        try:  # raw_decode reads the array and ignores whatever follows it
            written, _ = json.JSONDecoder().raw_decode(match.group(1))
        except ValueError:  # truncated, as these leaks often are: repair what is there
            written = _loads(match.group(1))
    recovered = [
        {"id": f"leaked_{number}_{index}", "name": str(call["name"]), "arguments": call.get("arguments") or {}}
        for index, call in enumerate(written if isinstance(written, list) else [])
        if isinstance(call, dict) and call.get("name")
    ]
    if recovered:
        payload["tool_calls"] = recovered
    logger.warning(
        "[JSON_AGENT] leaked_tool_calls call=%s %s | text=%s",
        number,
        "read back as " + ", ".join(call["name"] for call in recovered) if recovered
        else "could not be read back, so this step did nothing",
        preview(text),
    )
    return payload


def _llm_error(exc: Exception) -> LlmError:
    """Temporary errors (timeout, 429, 5xx) are retried by the agent, llm_retries times; the rest end its run."""
    return LlmError(
        f"{type(exc).__name__}: {exc}",
        temporary=classify_error(exc) == ErrorKind.RETRYABLE,
        status=status_code_of(exc),
    )


def _seconds_for_run() -> tuple[float, float]:
    """How long this run may take, and the reserve left behind for the rest of the node.

    Taken from the tightest live deadline - the portfolio_agent node's, or the turn's when that ends sooner - so
    the run always finishes inside it. A fixed limit of its own could outlast the node, and being cancelled by the
    node loses everything the run had found, answer and figures alike. Raise the deadline to give it more time:
    NODE_TIMEOUT_OVERRIDES["portfolio_agent"] and, when the turn binds first, TURN_TIMEOUT_SECONDS.
    """
    reserve = JSON_AGENT_RESERVE_SECONDS if JSON_AGENT_MAX_STEPS == 1 else JSON_AGENT_RESERVE_SECONDS_NEXT_STEP
    left = remaining_seconds(reserve=reserve)
    return (JSON_AGENT_MAX_SECONDS if left is None else min(JSON_AGENT_MAX_SECONDS, left)), reserve


def _answer_reserve(seconds: float) -> float:
    """Of a run's budget, what the agent keeps back to write its answer in (json_agent_core._finish_reserve)."""
    fixed = JSON_AGENT_CONFIG.finish_reserve_seconds
    half = seconds * 0.5
    return min(fixed, half) if fixed is not None else min(60.0, max(20.0, seconds * 0.2), half)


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
    """A real answer: written for the question, not refused, not rebuilt from raw results, not a stray reply.

    The agent ends a run on the second reply that calls no tool and keeps whatever that reply said as the answer,
    so a leaked tool call or an empty reply arrives here looking like a success. Neither is an answer: counting
    them as one is what sent a line of JSON to the RM in place of the figures.
    """
    text = (result.response or "").strip()
    if not result.answer or result.status == "invalid_input" or not text:
        return False
    if text.startswith(_NO_ANSWER_PREFIX):
        return False
    return not (result.debug.answer_format == "plain_text" and any(mark in text for mark in _NOT_AN_ANSWER))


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


def _evidence_text(result: JsonAgentResult, records: list[Any], names: list[str]) -> str:
    """The answer for the later steps: each figure a data tool worked out marked (AI calculated) and cited where
    the agent placed it, how those figures were worked out, and what the data did not hold.

    The agent cites its datasets by name ("[get_portfolio_holdings]"); each is swapped here for that tool result's
    own source token, so a citation sits on the fact it belongs to instead of in a list at the top.
    """
    calculated = [item for item in result.citations if item.note.startswith(_CALCULATED_NOTE)]
    unverified = _unverified(result)
    # Marked first, cited second: a source token carries an id, and marking figures after it could read a digit
    # of that id as one of the answer's own.
    text, cited = _cite_datasets(_mark_calculated(result.response, calculated), names, records)
    lines = [_RESULT_HEADER, "", text]
    if calculated:
        lines += [
            "",
            f"How the figures marked {AI_CALCULATED_EVIDENCE_LABEL} were worked out (background only; the field "
            "names in it are internal and never go to the RM):",
        ]
        lines += [
            f"- {', '.join(item.values)}: {_HOW_SUFFIX_RE.sub('', item.note.split(': ', 1)[-1])}"
            for item in calculated
        ]
    missing = [item for item in (result.answer or {}).get("unavailable") or [] if isinstance(item, dict)]
    if missing:
        lines += ["", "Not available in the data:", *(f"- {item.get('what')}: {item.get('reason')}" for item in missing)]
    if unverified:
        lines += ["", "Unverified figures: not returned by any data tool; treat as unconfirmed: " + ", ".join(unverified)]
    if not cited and len(records) > 1:
        # The agent cited nothing, so the other results' sources would be lost: name them for the block as a whole
        # rather than for any one figure in it.
        others = " ".join(
            SOURCE_REF_TOKEN.format(source_id=source.source_id)
            for record in records[:-1]
            for source in record.output.sources
        )
        if others:
            lines += ["", f"This analysis also covers the data of {others}"]
    return "\n".join(lines)


def _salvage(agent: JsonAgent, result: JsonAgentResult) -> str:
    """What a run that stopped before writing its answer still found: the results of its data tools.

    Only the tools that return values (JSON_AGENT_VALUE_TOOLS). A schema or a search says where data sits, not what
    it is, so carrying those on would take room from the figures. Each line names the call behind it, so the next
    step can tell a worked-out figure from one read straight out of the data. "" when it found nothing at all.
    """
    lines: list[str] = []
    used = 0
    for entry in agent.box.evidence.values():
        tool, stored = entry["tool"], entry["result"]
        if tool not in JSON_AGENT_VALUE_TOOLS or not stored.ok or stored.data in (None, {}, [], ""):
            continue
        arguments = entry.get("args") if isinstance(entry.get("args"), dict) else {}
        label = AI_CALCULATED_EVIDENCE_LABEL if _is_computed(tool, arguments) else ""
        line = "- %s(%s)%s: %s" % (
            tool,
            compact_json(arguments)[:300],
            f" {label}" if label else "",
            compact_json(stored.data)[:JSON_AGENT_SALVAGE_RESULT_CHARS],
        )
        if used + len(line) > JSON_AGENT_SALVAGE_MAX_CHARS:
            lines.append("- (further results were found but did not fit here)")
            break
        lines.append(line)
        used += len(line)
    if not lines:
        return ""
    header = _SALVAGE_HEADER.format(
        reason=_STOPPED_IN_WORDS.get(result.stopped_reason, "stopped (%s)" % result.stopped_reason),
    )
    return "\n".join([header, "", *lines])


def _is_computed(tool: str, arguments: dict) -> bool:
    """Does this call work its figures out, rather than read them? (aggregate and calculate always do)"""
    return tool in JSON_AGENT_COMPUTING_TOOLS or bool(arguments.get("compute"))


def _cite_datasets(text: str, names: list[str], records: list[Any]) -> tuple[str, int]:
    """Swap each "[dataset]" the agent wrote for that result's source token(s); returns the text and how many.

    A result with no source of its own has nothing to cite, so its name is removed rather than left in the answer:
    a dataset name is a tool name, and the RM never sees those.
    """
    cited = 0
    for name, record in zip(names, records):
        tokens = " ".join(SOURCE_REF_TOKEN.format(source_id=source.source_id) for source in record.output.sources)
        text, count = re.subn(r"\s*\[%s\]" % re.escape(name), (" " + tokens) if tokens else "", text)
        cited += count if tokens else 0
    return text, cited


def _mark_calculated(text: str, calculated: list[Any]) -> str:
    """Write (AI calculated) after the figures a data tool worked out, and after no others.

    Only the figures the agent's own citations name, matched exactly as they are written there. A value read
    straight from the data is never in that list, so it is never marked. Matching by value instead - what this did
    before - marked any figure that happened to equal a computed one, which is how a figure taken from the data
    came to be labelled as calculated.
    """
    written = {value for item in calculated for value in item.values}
    if not written:
        return text

    def mark(match: re.Match) -> str:
        figure = match.group(1)
        if figure not in written or _is_calendar(text, match.start(1), match.end(1), figure):
            return match.group(0)
        return f"{match.group(0)} {AI_CALCULATED_EVIDENCE_LABEL}"

    return _FIGURE_RE.sub(mark, text)


def _placed(group: list[int], records: list[Any], text: str) -> dict[int, MapReduceResult]:
    """The answer goes to the latest result; in a combined run the others point to it."""
    pointer = _COMBINED_POINTER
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
    seconds: float,
    salvaged: str,
) -> None:
    """What the run did, as the app log tells it.

    One [MAP_REDUCE] line always, so a run can be found among the others; [JSON_AGENT_NO_ANSWER] with the time it
    had and what to change when it wrote none; and with JSON_AGENT_VERBOSE the whole pipeline, one line per phase,
    step, tool call, LLM call, forced move, error and citation - enough to see where a run went wrong and on which
    values, without re-running it.
    """
    run, debug = result.usage, result.debug
    took = int((time.monotonic() - started) * 1000)
    (logger.info if answered else logger.warning)(
        "[MAP_REDUCE] level=%s target=%s json_agent_used=true answered=%s salvaged=%s status=%s stopped=%s "
        "verified=%s steps=%s llm_calls=%s llm_retries=%s llm_tokens_total=%s llm_tokens_output=%s tool_calls=%s "
        "tool_calls_failed=%s tool_calls_blocked=%s errors=%s warnings=%s ai_calculated=%s unverified=%s "
        "compactions=%s duration_ms=%s",
        level, target, answered, bool(salvaged), result.status, result.stopped_reason, result.verified,
        run.iterations, run.llm_calls.total, _retries(result), usage.total, usage.completion, run.tool_calls.total,
        run.tool_calls.failed, run.tool_calls.blocked_repeats, len(debug.errors), len(debug.warnings),
        calculated, unverified, run.context.compactions, took,
    )
    if not answered:
        # Why there is no write-up, with the numbers that decide it. Nearly always time: the run spent its seconds
        # on tool turns and had none left to write in.
        logger.warning(
            "[JSON_AGENT_NO_ANSWER] target=%s stopped_in_phase=%s %s | budget %.0fs of which %.0fs reserved for the "
            "answer, used %.0fs over %s step(s) and %s llm call(s) | %s | raise "
            "NODE_TIMEOUT_OVERRIDES['portfolio_agent'] and TURN_TIMEOUT_SECONDS, or lower "
            "JSON_AGENT_CONFIG.max_iterations | written so far: %s",
            target, debug.phases[-1].phase if debug.phases else "-", _why(result), seconds,
            _answer_reserve(seconds), took / 1000, run.iterations, run.llm_calls.total,
            "the figures its tools returned are passed on" if salvaged else "nothing is passed on from this run",
            preview(result.response),
        )
    if not JSON_AGENT_VERBOSE:
        return
    logger.info(
        "[JSON_AGENT_RUN] target=%s now_utc=%s path=%s datasets=%s",
        target, debug.now_utc, " -> ".join(phase.phase for phase in debug.phases), preview(debug.datasets),
    )
    for phase in debug.phases:
        logger.info(
            "[JSON_AGENT_PHASE] target=%s phase=%s chosen_by=%s llm_calls=%s why=%s",
            target, phase.phase, phase.chosen_by, phase.llm_calls, preview(phase.thought or ""),
        )
    for step in debug.steps:
        logger.info(
            "[JSON_AGENT_STEP] target=%s step=%s phase=%s tools=%s thought=%s",
            target, step.iteration, step.phase, [call.get("name") for call in step.tool_calls],
            preview(step.llm_note or ""),
        )
        for call in step.tool_calls:
            failed = call.get("status") != "ok"
            (logger.warning if failed else logger.info)(
                "[JSON_AGENT_TOOL] target=%s step=%s tool=%s status=%s ms=%s args=%s %s=%s",
                target, step.iteration, call.get("name"), call.get("status"), call.get("ms"),
                preview(call.get("args")), "error" if failed else "result",
                preview(call.get("result_preview") or ""),
            )
    for override in debug.overrides:
        # Python, not the model, changed the phase: the one place a run is cut short on purpose.
        logger.warning(
            "[JSON_AGENT_FORCED] target=%s step=%s from_phase=%s forced_phase=%s why=%s",
            target, override.get("iteration"), override.get("from"), override.get("forced"), override.get("reason"),
        )
    for call in run.per_call:
        logger.info(
            "[JSON_AGENT_LLM] target=%s call=%s purpose=%s prompt_tokens=%s completion_tokens=%s cached_tokens=%s "
            "tool_calls=%s ms=%.0f",
            target, call.n, call.purpose, call.prompt, call.completion, call.cached_prompt, call.tool_calls, call.ms,
        )
    for error in debug.errors:
        logger.warning(
            "[JSON_AGENT_ERROR] target=%s step=%s type=%s tool=%s code=%s message=%s args=%s hint=%s",
            target, error.iteration, error.type, error.tool, error.code, preview(error.message),
            preview(error.args), preview(error.hint or ""),
        )
    for warning in debug.warnings:
        logger.info("[JSON_AGENT_WARNING] target=%s %s", target, preview(warning))
    for citation in result.citations:
        logger.info(
            "[JSON_AGENT_CITATION] target=%s kind=%s values=%s label=%s note=%s",
            target, "ai_calculated" if citation.note.startswith(_CALCULATED_NOTE) else "unverified",
            citation.values, citation.label, citation.note,
        )
    if salvaged:
        logger.warning("[JSON_AGENT_SALVAGE] target=%s chars=%s data=%s", target, len(salvaged), preview(salvaged))
    logger.info("[JSON_AGENT_ANSWER] target=%s answer=%s", target, preview(result.response))
