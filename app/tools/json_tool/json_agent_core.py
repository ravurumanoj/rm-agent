"""The agent loop: phases, tool calls, verification, compaction, delegation.

Part 4 of the agent core, and the one most callers touch.  It brings together
``json_agent_data.py`` (the data), ``json_agent_tools.py`` (the nine tools),
``json_agent_prompts.py`` (every word sent to the model) and
``json_agent_llm.py`` (how the model is called and measured).

What is inside:

1.  ``JsonAgentResult`` - what ``run()`` gives back.
2.  ``_RunState``      - everything that changes during one run.
3.  ``JsonAgent``      - the loop: phases, parallel tool calls, error policy,
    map-reduce compaction, delegation and usage counting.
4.  Helpers for compaction.
5.  ``create_json_agent`` / ``run_json_agent`` - the two functions most callers use.

How one turn works
------------------
The LLM replies with a one-line thought, some tool calls (or the final
answer), and - through the ``next_step`` control tool - the phase it wants
to go to next.  Python runs the tools, checks that the phase move is
allowed, and appends the results.  Python never suggests a phase; it only
steps in at a hard limit (context full, steps or time exhausted, error
budget spent), and every such override is recorded in
``result.debug.overrides``.

The phases are ``analyse`` (decide how to work), ``work`` (fetch and
calculate), ``compact`` (shrink the history without losing numbers),
``delegate`` (split the question across sub-agents), ``consolidate``
(combine their findings) and ``finish``.

Typical use::

    from json_agent_module.json_agent_core import create_json_agent

    agent = create_json_agent(llm=llm, data=clients, verbose=True)
    result = agent.run("What is the total equity value of C1001?")
    print(result.response, result.usage.tokens.total)
"""

from __future__ import annotations

import asyncio
import json
import math
from decimal import Decimal
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

try:  # as a package: json_agent_module.json_agent_core
    from . import json_agent_prompts as prompts
    from .json_agent_data import (
        JsonAgentConfig,
        ToolError,
        ToolFailure,
        ToolResult,
        compact_json,
        estimate_tokens,
        resolve_path,
        to_number,
        tokenizer_name,
    )
    from .json_agent_llm import (
        DebugErrorEntry,
        DebugInfo,
        LlmError,
        LlmReply,
        PerCall,
        PhaseEntry,
        RateLimiter,
        StepEntry,
        ToolCallRequest,
        ToolUsage,
        Usage,
        Verbose,
        classify_llm_error,
        detect_adapter,
        extract_json_object,
    )
    from .json_agent_tools import CONTROL_TOOLS, DATA_TOOLS, ToolBox, build_tool_definitions
except ImportError:  # the core files dropped into a folder of their own
    import json_agent_prompts as prompts  # type: ignore[no-redef]
    from json_agent_data import (  # type: ignore[no-redef]
        JsonAgentConfig,
        ToolError,
        ToolFailure,
        ToolResult,
        compact_json,
        estimate_tokens,
        resolve_path,
        to_number,
        tokenizer_name,
    )
    from json_agent_llm import (  # type: ignore[no-redef]
        DebugErrorEntry,
        DebugInfo,
        LlmError,
        LlmReply,
        PerCall,
        PhaseEntry,
        RateLimiter,
        StepEntry,
        ToolCallRequest,
        ToolUsage,
        Usage,
        Verbose,
        classify_llm_error,
        detect_adapter,
        extract_json_object,
    )
    from json_agent_tools import CONTROL_TOOLS, DATA_TOOLS, ToolBox, build_tool_definitions  # type: ignore[no-redef]

__all__ = [
    "JsonAgent",
    "JsonAgentResult",
    "Citation",
    "JsonAgentConfig",
    "create_json_agent",
    "run_json_agent",
    "RateLimiter",
    "LlmError",
    "detect_adapter",
]


# ---------------------------------------------------------------------------
# 1. The result of a run
# ---------------------------------------------------------------------------

class Citation(BaseModel):
    """The figures in an answer that were worked out rather than read.

    One citation per tool call, so a single grouped ``aggregate`` behind a
    ten-row table is one entry with ten values, not ten entries.  Values read
    straight from the data are not cited at all: their absence is the signal
    that they come from the data as it stands.

    Attributes:
        label: what the figures are, taken from the answer's ``key_values``
            where one matches, otherwise built from the call.
        values: the figures this call produced, as the answer writes them.
        note: one line saying how they were worked out.
    """

    model_config = ConfigDict(extra="forbid")

    label: str
    values: list[str] = Field(default_factory=list)
    note: str


class JsonAgentResult(BaseModel):
    """What ``run()`` returns.

    Attributes:
        response: the answer in words, ready to show to a user.
        status: ``success``, ``partial``, ``llm_error``, ``invalid_input`` or ``timeout``.
        stopped_reason: why the loop ended.
        answer: the structured ``final_answer`` (key values, evidence, ...).
        verified: Python checked that every evidence path exists and that every
            figure the answer states - in ``key_values`` and in the text, as
            written there (rounding included) - came from a tool result.  Row
            numbers, years, dates and numbers from the question are not
            figures.  ``False`` means the answer is still shown, but at least
            one figure could not be backed up; ``citations`` lists it.
        citations: the figures in the answer that a tool worked out, and the
            ones no tool returned at all.  Everything else in the answer was
            read from the data, so it is deliberately not listed.
        usage: calls, tokens, timings.
        debug: errors, steps, phases, overrides.
        messages: the whole chat history, only when ``return_messages`` is on.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    response: str = ""
    status: Literal["success", "partial", "llm_error", "invalid_input", "timeout"] = "success"
    stopped_reason: str = "final_answer"
    answer: dict | None = None
    verified: bool = False
    citations: list[Citation] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    debug: DebugInfo = Field(default_factory=DebugInfo)
    messages: list[dict] | None = None
    tasks: list["JsonAgentResult"] | None = None
    load_report: list[dict] | None = None
    # Every number this run's tools returned (sub-agents included), so the
    # agent that delegated can check a consolidated answer against them.
    _evidence: set[float] = PrivateAttr(default_factory=set)



# ---------------------------------------------------------------------------
# 2. Run state
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def _numbers_in(text: str) -> set[float]:
    """Every number written in a piece of text, "5 lakh" also as 500000."""
    found: set[float] = set()
    for item in _NUMBER_RE.findall(text):
        try:
            found.add(float(item))
        except ValueError:  # pragma: no cover - defensive
            pass
    for match in _WRITTEN_NUMBER_RE.finditer(text):
        value = _written_value(match.group(0))
        if value is not None:
            found.add(value)
    return found


_PLAIN_DECIMAL_RE = re.compile(r"-?[\d,]+(?:\.(\d+))?")


def _is_one_of(value: float, pool: set[float], written: str | None = None) -> bool:
    """Did a tool really produce this number? (rounding of a cent is allowed)

    When the way the answer wrote the figure is known, rounding to the
    decimals it shows is allowed as well: "19.1%" for a tool's 19.1234, or
    "1,036,920" for 1,036,919.6, or "33.51 lakh" for 3,351,286.  Used both to
    check the final answer and to check the facts that compaction keeps, so a
    number can never be invented at either point.
    """
    tolerance = 0.01
    if written:
        number, scale = _scaled(written)
        shape = _PLAIN_DECIMAL_RE.fullmatch(number.strip())
        if shape:
            tolerance = max(tolerance, 0.5 * 10 ** -len(shape.group(1) or "") * scale)
    tolerance += 1e-9  # a figure exactly half-way rounds either way
    return any(abs(value - seen) <= max(tolerance, abs(value) * 1e-6) for seen in pool)


# Amounts are often written with a scale - "₹33.51 lakh", "1.87 crore", "₹65M" -
# and are checked at that size.  A lone "L" or "B" is left out: too often a word.
_SCALES = {
    "k": 1e3, "thousand": 1e3, "lac": 1e5, "lacs": 1e5, "lakh": 1e5, "lakhs": 1e5,
    "m": 1e6, "mn": 1e6, "million": 1e6, "cr": 1e7, "crore": 1e7, "crores": 1e7,
    "bn": 1e9, "billion": 1e9,
}
_SCALE_WORDS = "|".join(sorted(_SCALES, key=len, reverse=True))

# The currency a figure may be written with, between its sign and its digits:
# "-$28,199,059.44", "-USD 7,421,295.56".  Without this the sign is not part of
# the figure, so a negative amount reads as positive and is reported as one no
# tool returned.  to_number strips the currency again when the figure is valued.
_CURRENCY_MARK = (
    r"(?:[\u20b9$\u20ac\u00a3\u00a5\u20a9\u20bd\u00a2\u20aa\u20ba]"
    r"|(?:INR|USD|EUR|GBP|JPY|CHF|AUD|CAD|SGD|AED|CNY|HKD|RS)\.?[  ])"
)

# A number as a person writes it, so "1,284,500" and "12,84,500" are one number
# and not three.  The boundaries keep identifiers out: the "-00532" of a code
# like CP-00532 is part of a name, not a figure anybody worked out.  A comma
# after the number ("₹1,036,920, up from ...") is punctuation, not part of it.
_WRITTEN_NUMBER_RE = re.compile(
    rf"(?<![\w.,-])(?:-\s?)?(?:{_CURRENCY_MARK}\s?)?-?\d+(?:,\d+)*(?:\.\d+)?"
    rf"(?:\s?(?:{_SCALE_WORDS})\b)?(?![\w-])",
    re.IGNORECASE,
)


def _scaled(written: str) -> tuple[str, float]:
    """Split a written figure into its number and its scale: "33.51 lakh" -> ("33.51", 1e5)."""
    match = re.fullmatch(r"(.*?\d)\s?([A-Za-z]+)", written.strip())
    if match and match.group(2).lower() in _SCALES:
        return match.group(1), _SCALES[match.group(2).lower()]
    return written, 1.0


def _written_value(written: str) -> float | None:
    """The value of a figure as written, its scale applied; ``None`` if it is not a number."""
    number, scale = _scaled(written)
    converted = to_number(number)
    return float(converted.value) * scale if converted.status == "ok" else None

# Below this, a bare whole number written in the text and matching no tool
# result is a rank, a list position or a count the reader can see for
# themselves ("| 3 | CP-00593 |"), not a figure that was invented.  Figures
# in ``key_values`` are checked whatever their size: there the model is
# asserting a number rather than numbering a row.
_ENUMERATION_LIMIT = 20

# A year, or the day of a written-out date ("29 Dec 2026", "Dec 29"), places
# the answer in time; it is not a figure a tool should have returned.
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_MONTH_BEFORE_RE = re.compile(_MONTH + r"\s{1,3}$", re.IGNORECASE)
_MONTH_AFTER_RE = re.compile(r"\s{1,3}(?:of\s+)?" + _MONTH + r"(?![a-z])", re.IGNORECASE)


# "12M", "3M", "36M": a period in months ("Trailing 12M TWR"), not millions.
# With a currency in front ("₹12M") it is an amount, and is checked.
_PERIOD_RE = re.compile(r"(\d{1,2})[mM]")
_CURRENCY_BEFORE_RE = re.compile(r"(?:₹|\$|€|£|rs\.?|inr|usd|eur|gbp)\s?$", re.IGNORECASE)


def _is_calendar(text: str, start: int, end: int, written: str) -> bool:
    """Is the number at ``text[start:end]`` a year, the day of a date, or a period in months?"""
    period = _PERIOD_RE.fullmatch(written)
    if period and int(period.group(1)) <= 60:
        return not _CURRENCY_BEFORE_RE.search(text[max(0, start - 5) : start])
    if not written.isdigit():
        return False
    value = int(written)
    if len(written) == 4 and 1900 <= value <= 2100:
        return True
    return value <= 31 and bool(
        _MONTH_BEFORE_RE.search(text[max(0, start - 12) : start]) or _MONTH_AFTER_RE.match(text, end)
    )


def _record_source(args: Mapping[str, Any]) -> str:
    """Which records a query_records call reads: its dataset, path and filter.

    Pages of one list differ in offset and limit, and the model sometimes
    changes the fields it selects between pages - they still read the same
    records, and count once.
    """
    return _fingerprint("query_records", {key: args.get(key) for key in ("dataset", "path", "where")})


def _is_id_name(name: Any) -> bool:
    """``transaction_id``, ``clientId``, ``id``: a field that names a record."""
    text = str(name)
    return text.lower() == "id" or text.lower().endswith("_id") or (len(text) > 2 and text.endswith("Id"))


def _listing_cell(value: Any) -> str:
    """One cell of a listing Python writes: numbers with thousands separators, — for nothing."""
    if value is None or isinstance(value, float) and not math.isfinite(value):
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return format(Decimal(repr(value)), ",f")
    if isinstance(value, int):
        return str(value)
    text = compact_json(value) if isinstance(value, (dict, list)) else str(value)
    if len(text) > 120:
        text = text[:117] + "..."
    return text.replace("\n", " ").replace("|", "\\|").strip() or "—"


_TABLE_SEPARATOR_RE = re.compile(r"\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?")


def _table_cells(line: str) -> list[str]:
    """The cells of one pipe-table row; an escaped ``\\|`` stays inside its cell."""
    cells = re.split(r"(?<!\\)\|", line.strip())
    if cells and not cells[0].strip():
        cells = cells[1:]
    if cells and not cells[-1].strip():
        cells = cells[:-1]
    return cells


def _table_row_count(text: str) -> int:
    """How many data rows the pipe tables of the answer hold together."""
    lines = text.splitlines()
    count = 0
    for index, line in enumerate(lines):
        if index >= 2 and line.strip().startswith("|") and not _TABLE_SEPARATOR_RE.fullmatch(line.strip()):
            # a data row: some line above it, up to the last non-row, is a separator
            above = index - 1
            while above >= 0 and lines[above].strip().startswith("|") and not _TABLE_SEPARATOR_RE.fullmatch(lines[above].strip()):
                above -= 1
            if above >= 0 and _TABLE_SEPARATOR_RE.fullmatch(lines[above].strip()):
                count += 1
    return count


def _table_problems(text: str) -> list[str]:
    """Pipe tables in the answer whose rows do not have as many cells as their header."""
    problems: list[str] = []
    lines = text.splitlines()
    index = 0
    while index < len(lines) - 1:
        line = lines[index].strip()
        if not (line.startswith("|") and _TABLE_SEPARATOR_RE.fullmatch(lines[index + 1].strip())):
            index += 1
            continue
        header = _table_cells(line)
        bad: list[int] = []
        row = index + 2
        while row < len(lines) and lines[row].strip().startswith("|"):
            if len(_table_cells(lines[row])) != len(header):
                bad.append(row - index - 1)
            row += 1
        if bad:
            shown = ", ".join(str(number) for number in bad[:12]) + (" ..." if len(bad) > 12 else "")
            title = " | ".join(cell.strip() for cell in header)[:80]
            problems.append(
                f"the table with columns [{title}] has {len(header)} columns, but row(s) {shown} "
                "have a different number of cells"
            )
        index = row
    return problems


# A minus written as the Unicode sign or an en dash right before a digit
# ("−6.72%", "–4.70%"), as models often write it.  A dash after a letter or a
# digit is part of an id, a date or a range ("PF-01-01", "1–29") and stays.
_UNICODE_MINUS_RE = re.compile(r"(?<![\w.,])[\u2212\u2013](?=\d)")


def _figures_of(value: Any) -> list[str]:
    """The figures in one key value, as written: ``1036920``, ``"INR 10,36,920"``, ``"19.5%"``."""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [str(value)]
    if isinstance(value, float):
        return [repr(value)] if math.isfinite(value) else []
    if isinstance(value, str):
        value = _UNICODE_MINUS_RE.sub("-", value)
        return [
            match.group(0)
            for match in _WRITTEN_NUMBER_RE.finditer(value)
            if _written_value(match.group(0)) is not None
        ]
    return []


def _all_numbers(value: Any, found: set[float]) -> None:
    """Every number inside a result, however deeply it is nested."""
    if isinstance(value, bool):
        return  # True is not 1 here
    if isinstance(value, (int, float)):
        found.add(float(value))
        return
    if isinstance(value, str):
        converted = to_number(value)
        if converted.status == "ok":
            found.add(float(converted.value))
        return
    if isinstance(value, Mapping):
        for item in value.values():
            _all_numbers(item, found)
    elif isinstance(value, list):
        for item in value:
            _all_numbers(item, found)


def _numbers_at(value: Any, keys: set[str], found: set[float]) -> None:
    """The numbers stored under any of ``keys``, however deeply nested.

    This is what separates a figure a tool worked out from one it merely read:
    in a ``query_records`` result only the ``compute`` aliases were worked out,
    the other fields are the data as it stands.
    """
    if isinstance(value, Mapping):
        for name, item in value.items():
            if name in keys:
                _all_numbers(item, found)
            else:
                _numbers_at(item, keys, found)
    elif isinstance(value, list):
        for item in value:
            _numbers_at(item, keys, found)


def _numbers_outside(value: Any, keys: set[str], found: set[float]) -> None:
    """Every number except the ones under ``keys``.

    The other half of the same split: an ``aggregate`` result is computed
    throughout except for the group keys, which are values read from records.
    """
    if isinstance(value, Mapping):
        for name, item in value.items():
            if name not in keys:
                _numbers_outside(item, keys, found)
    elif isinstance(value, list):
        for item in value:
            _numbers_outside(item, keys, found)
    else:
        _all_numbers(value, found)


def _looks_like_a_row_number(written: str, value: float) -> bool:
    """Is this the number of a row rather than a figure in it?"""
    return "." not in written and "," not in written and abs(value) <= _ENUMERATION_LIMIT


@dataclass
class _Produced:
    """What one tool call put into the run: the figures it worked out, and the
    values it only read."""

    result_id: str
    tool: str
    args: Mapping[str, Any]
    result: ToolResult
    computed: set[float] = field(default_factory=set)
    read: set[float] = field(default_factory=set)


@dataclass
class _CallRecord:
    """What happened the last time this exact tool call was made."""

    code: str | None
    count: int
    result: ToolResult | None


@dataclass
class _RunState:
    """Everything that changes during one run.

    Kept in its own object so one agent can answer several questions, one
    after another, without state leaking between them.
    """

    question: str
    messages: list[dict]
    usage: Usage
    debug: DebugInfo
    started: float
    phase: str = "analyse"
    iteration: int = 0
    final_answer: dict | None = None
    notes: list[str] = field(default_factory=list)
    phase_changed: bool = True
    calls: dict[str, _CallRecord] = field(default_factory=dict)
    tool_errors: int = 0
    turns_all_failed: int = 0
    turns_without_data: int = 0
    missing_streak: int = 0
    delegation_rounds: int = 0
    delegation_blocked: bool = False
    bad_plans: int = 0
    force_tool_choice: Any = None
    stopped_reason: str = "final_answer"
    status: str = "success"
    evidence_retry: bool = False
    text_retry: bool = False
    finished: bool = False
    verified: bool = False
    response_override: str | None = None
    sub_results: list["JsonAgentResult"] = field(default_factory=list)
    # Every number the sub-agents' tools returned: their toolboxes are their
    # own, so without this a correct consolidated figure looks invented.
    sub_evidence: set[float] = field(default_factory=set)
    # The date and time every LLM call of this run is told (UTC), taken once.
    now: datetime | None = None
    # Seconds from the start by which work must stop; the rest of
    # timeout_seconds is kept for writing the final answer.
    work_until: float = float("inf")
    # Why the loop stopped without an answer (steps or time), for the final call.
    finish_reason: str | None = None
    # How many sub-task results the history already carries.
    findings_sent: int = 0
    # An answer sent back once for a re-write (a figure no tool returned, a
    # broken table): kept, so a run that ends before the re-write still
    # delivers what the model wrote instead of raw tool results.
    rejected_answer: dict | None = None
    rewrite_pending: bool = False

    def elapsed(self) -> float:
        return time.monotonic() - self.started


def _fingerprint(name: str, arguments: Any) -> str:
    """Tool name + normalised arguments, used to spot repeated calls.

    A call that already failed is not run again: the LLM is told what it
    got last time and asked to change the arguments or finish.  A call that
    already succeeded is served from the cache.
    """
    try:
        normalised = json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:  # pragma: no cover - defensive
        normalised = str(arguments)
    return f"{name}|{normalised}"


def _run_to_end(coroutine: Any) -> Any:
    """``asyncio.run``, without waiting for threads the time limit abandoned.

    A synchronous LLM client runs in a worker thread, and a call that hangs
    cannot be stopped from outside.  ``asyncio.run`` joins every worker
    thread before it returns, so one hung call held ``run()`` for as long as
    the client's own timeout - well past ``timeout_seconds``.  Here the
    answer comes back on time; the abandoned call ends in the background.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        try:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()  # shuts the worker threads' pool down without waiting for them


# ---------------------------------------------------------------------------
# 3. The agent
# ---------------------------------------------------------------------------


class JsonAgent:
    """Answers questions about JSON data with an LLM and the tools in ``json_agent_tools.py``.

    The LLM is passed in and used as it is: the agent never creates a model and
    never sets temperature or any other sampling option.

    Args:
        llm: a LangChain chat model, an OpenAI-compatible client, or any
            callable that takes text and returns text.
        data: the data for a single dataset (dict or list).
        datasets: several datasets as ``{"name": data}``.  Use this instead of
            ``data`` when the question spans more than one source.
        verbose: ``False``, ``True`` (one block per turn) or ``2`` (everything).
        model: the deployment / model name, needed only for a raw
            OpenAI-style client.
        config: a :class:`JsonAgentConfig` with the limits.  Every limit has
            a default, so this is only needed to change one.
        limiter: a shared :class:`RateLimiter`.  Pass the service's limiter
            so every agent draws on one quota, since the quota belongs to
            the deployment rather than to an agent.
        name: shown in verbose output and logs.
        sub_question: set for a sub-agent.  Appends block B9, which carries
            the sub-agent's own task, to the normal system prompt.
        upstream_findings: what earlier tasks found, for a sub-agent.
        instructions: your own instructions - conventions, definitions, tone -
            added to the system prompt and passed to any sub-agents.  They
            cannot relax the rules on numbers and evidence.

    Example:
        >>> agent = JsonAgent(llm, data=clients, verbose=True)        # doctest: +SKIP
        >>> result = agent.run("How many clients are there?")          # doctest: +SKIP
        >>> result.response                                            # doctest: +SKIP
        'There are 3 clients.'
    """

    def __init__(
        self,
        llm: Any,
        data: Any = None,
        *,
        datasets: Mapping[str, Any] | None = None,
        verbose: bool | int = False,
        model: str | None = None,
        config: JsonAgentConfig | None = None,
        limiter: "RateLimiter | None" = None,
        name: str = "agent",
        sub_question: str | None = None,
        upstream_findings: str | None = None,
        dataset_name: str = "data",
        mode: str = "auto",
        extra_context: str | None = None,
        instructions: str | None = None,
    ):
        if data is None and not datasets:
            raise ValueError("pass data=... for one dataset or datasets={...} for several")
        self.config = config or JsonAgentConfig()
        self.name = name
        self.adapter = detect_adapter(llm, model, self.config.max_output_tokens)
        self.box = ToolBox(dict(datasets) if datasets else {dataset_name: data}, self.config)
        self.limiter = limiter or RateLimiter(
            self.config.requests_per_minute,
            self.config.tokens_per_minute,
            self.config.max_concurrent_llm_calls,
        )
        self.verbose = Verbose(verbose, name)
        self._verbose_level = verbose
        self.sub_question = sub_question
        self.upstream_findings = upstream_findings
        # auto: the LLM chooses one agent or several, from the dataset sizes.
        # single / multi: the caller has decided, and Python enforces it.
        self.mode = mode if mode in ("auto", "single", "multi") else "auto"
        self.extra_context = extra_context
        self.instructions = instructions
        self.tool_definitions = build_tool_definitions(prompts.TOOL_DESCRIPTIONS)
        self._tool_definition_tokens = estimate_tokens(self.tool_definitions)
        self._system_prompt: str | None = None
        self._prompt_versions: dict[str, str] = {}
        self._schema_tokens = 0

    # -- system prompt -----------------------------------------------------

    def system_prompt(self) -> str:
        """Build the system prompt once and reuse it, byte for byte.

        Rebuilding it per turn would change the cached prefix and make the
        provider re-charge the whole prompt on every call.
        """
        if self._system_prompt is None:
            catalog = self.box.dataset_catalog()
            schema = self.box.schema_blocks()
            reference = None
            if not self.adapter.supports_tools:
                reference = prompts.tool_reference(self.tool_definitions)
            text, versions = prompts.build_system_prompt(
                dataset_catalog=catalog,
                schema_summary=schema,
                several_datasets=len(self.box.store.datasets) > 1,
                answer_style=self.config.answer_style,
                tool_reference=reference,
                sub_question=self.sub_question,
                upstream_findings=self.upstream_findings,
            )
            if self.mode == "single":
                text += "\n\nThe caller has fixed this run to ONE agent: choose work, never delegate."
            elif self.mode == "multi":
                text += (
                    "\n\nThe caller has fixed this run to SEVERAL agents: choose delegate with a plan, "
                    "one task per independent part of the question."
                )
            if self.extra_context:
                text += "\n\n## Note\n" + self.extra_context
            if self.instructions:
                text += (
                    "\n\n## Instructions from the caller\nFollow these as well. Where one conflicts "
                    "with the rules above on numbers and evidence, those rules win.\n" + self.instructions
                )
            self._system_prompt = text
            self._prompt_versions = versions
            self._schema_tokens = estimate_tokens(catalog) + estimate_tokens(schema)
        return self._system_prompt

    # -- public API --------------------------------------------------------

    def run(self, question: str, now: datetime | None = None) -> JsonAgentResult:
        """Answer one question (synchronous).

        Safe to call from a thread pool, for example from a FastAPI endpoint
        that is not async.  Inside a running event loop it starts its own loop
        in a worker thread, so it never clashes with the caller's loop.

        ``now`` is when the question was received (UTC); every LLM call of the
        run is told this time.  Left out, it is taken here, on arrival.
        """
        now = now or datetime.now(timezone.utc)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return _run_to_end(self.arun(question, now=now))

        box: dict[str, Any] = {}

        def worker() -> None:
            try:
                box["result"] = _run_to_end(self.arun(question, now=now))
            except BaseException as exc:  # pragma: no cover - re-raised below
                box["error"] = exc

        thread = threading.Thread(target=worker, name=f"json-agent-{self.name}")
        thread.start()
        thread.join()
        if "error" in box:
            raise box["error"]
        return box["result"]

    async def arun(self, question: str, now: datetime | None = None) -> JsonAgentResult:
        """Answer one question (asynchronous).

        ``now`` is when the question was received (UTC); every LLM call of the
        run - sub-agents and compaction included - is told this same time.
        Left out, it is taken here, before any loading or schema work.
        """
        now = now or datetime.now(timezone.utc)
        if not isinstance(question, str) or not question.strip():
            return JsonAgentResult(
                response="No question was given.",
                status="invalid_input",
                stopped_reason="invalid_input",
            )

        # Schema and catalog are built once per agent; on big data that takes
        # seconds, so it runs in a thread and the event loop stays free for
        # every other request of the service.
        await asyncio.to_thread(self.system_prompt)
        state = self._start(question, now)
        # Work stops at work_until; the time after it is kept for the final
        # answer.  So a run cut short - by the clock, the step limit or a
        # failing LLM - still ends with an answer the model wrote from what it
        # found, and still inside timeout_seconds.
        stopped_by: str | None = None
        allow_llm = True
        llm_failed = False
        try:
            await asyncio.wait_for(self._loop(state), timeout=max(0.1, state.work_until - state.elapsed()))
        except asyncio.TimeoutError:
            stopped_by = "the time limit was reached"
            state.stopped_reason = "timeout"
            self._record_override(state, "finish", stopped_by)
        except LlmError as error:
            llm_failed = True
            stopped_by = f"the LLM call failed: {error.message}"
            state.stopped_reason = "llm_error"
            # A permanent error (auth, a bad request, a context that is too long)
            # would fail the final call the same way, so that one is not tried.
            allow_llm = error.temporary
            state.debug.errors.append(
                DebugErrorEntry(iteration=state.iteration, type="llm", message=error.message, code=str(error.status or ""))
            )
            self.verbose.event(f"LLM error: {error.message}", "red")
        if state.final_answer is None:
            await self._finish_late(state, stopped_by or state.finish_reason or "the run ended early", allow_llm)
        if llm_failed:
            state.status = "llm_error"
        return self._build_result(state)

    # -- the loop ---------------------------------------------------------

    def _start(self, question: str, now: datetime) -> _RunState:
        """Set up a fresh run: messages, counters and the first phase."""
        # The time the question was received goes at the end of the system
        # prompt, so "this month" or "the last 30 days" can be read against
        # today.  It is one value for the whole run: every call sends the same
        # system prompt, and the cached prompt prefix stays valid.
        now_text, now_version = prompts.now_block(now)
        system = self.system_prompt() + "\n\n" + now_text
        self.box.today = now.date()  # "last_days" counts back from the same day the model is told
        state = _RunState(
            question=question,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": question}],
            usage=Usage(),
            debug=DebugInfo(
                llm={"adapter": self.adapter.kind, "model": self.adapter.model_name},
                prompt_versions={**self._prompt_versions, **now_version},
                datasets=self.box.dataset_facts(),
                now_utc=now.isoformat(timespec="seconds"),
            ),
            started=time.monotonic(),
            now=now,
            work_until=self.config.timeout_seconds - self._finish_reserve(),
        )
        state.usage.token_breakdown.method = f"estimated with {tokenizer_name()}"
        state.debug.phases.append(PhaseEntry(phase="analyse", chosen_by="start"))
        self.verbose.question(question)
        return state

    async def _loop(self, state: _RunState) -> None:
        """Run turns until there is an answer, or a limit says stop."""
        while state.iteration < self.config.max_iterations and not state.finished:
            if not self._time_for_another_step(state):
                # Another step would run into the time kept for the answer:
                # stop here, and let the final answer use all the time left.
                state.finish_reason = "the time limit is close"
                state.stopped_reason = "timeout"
                self._record_override(state, "finish", state.finish_reason)
                return
            state.iteration += 1
            state.usage.iterations = state.iteration

            if state.phase_changed:
                state.messages.extend(
                    prompts.build_messages(state.phase, {"phase_changed": True, "status": None, "notes": []})
                )
                state.phase_changed = False
                state.debug.prompt_versions.update(prompts.phase_versions(state.phase))
            payload = state.messages + prompts.build_messages(
                state.phase,
                {"phase_changed": False, "status": self._status_line(state), "notes": list(state.notes)},
            )
            state.notes.clear()

            purpose = "consolidate" if state.phase == "consolidate" else "agent"
            reply = await self._call_llm(
                state, payload, purpose=purpose, tool_choice=state.force_tool_choice, announce=False
            )
            state.force_tool_choice = None
            state.rewrite_pending = False

            thought = self._thought_of(reply)
            # The step's header first, then the LLM call it made: printed inside
            # the call, that line used to land under the previous step.
            self.verbose.turn(state.iteration, state.phase, thought)
            entry = state.usage.per_call[-1]
            self.verbose.call(purpose, reply, entry.ms, entry.n)
            step = StepEntry(iteration=state.iteration, phase=state.phase, llm_note=thought)
            state.debug.steps.append(step)

            if not reply.tool_calls:
                if await self._handle_plain_text(state, reply):
                    break
                continue

            state.messages.append(self._assistant_message(reply))
            results = await self._execute(state, reply.tool_calls, step)
            for call, result in results:
                state.messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": compact_json(result.for_llm()),
                    }
                )

            if await self._advance(state, results):
                break

            await self._check_limits(state)

        if not state.finished and state.final_answer is None:
            # The answer is written by arun, with the time that is left.
            state.finish_reason = f"the limit of {self.config.max_iterations} steps was reached"
            if state.stopped_reason == "final_answer":  # still the default: no other limit stopped it
                state.stopped_reason = "max_iterations"

    def _finish_reserve(self) -> float:
        """Seconds kept at the end of the run for the final answer.

        20% of the limit, at least 20 s and at most 60 s, and never more than
        half the limit.  The floor is what a model needs to write an answer:
        measured on Claude through the gateway, a reply of 700-1,000 tokens
        took 10-18 s, so a 9 s reserve (20% of 45 s) always ran out.
        """
        half = self.config.timeout_seconds * 0.5
        if self.config.finish_reserve_seconds is not None:
            return min(self.config.finish_reserve_seconds, half)
        return min(60.0, max(20.0, self.config.timeout_seconds * 0.2), half)

    @staticmethod
    def _time_for_another_step(state: _RunState) -> bool:
        """Can one more step finish before the working time ends?

        A step is judged by the average of the steps so far, so a run whose
        steps take 40 s stops starting new ones 40 s before the end, and one
        whose steps take 5 s works on almost to the end.
        """
        elapsed = state.elapsed()
        if elapsed >= state.work_until:
            return False
        if state.iteration == 0:
            return True
        return elapsed + elapsed / state.iteration <= state.work_until

    def _status_line(self, state: _RunState) -> str:
        """The facts the LLM needs in order to decide for itself.

        Step, context size, errors used and time spent, all counted by
        Python.  Facts only: the line never tells the model what to do.
        """
        return prompts.status_line(
            phase=state.phase,
            step=state.iteration,
            max_steps=self.config.max_iterations,
            context_tokens=self._context_tokens(state),
            context_budget=self.config.context_budget_tokens,
            trigger_tokens=self.config.compaction_trigger_tokens,
            tool_errors=state.tool_errors,
            max_tool_errors=self.config.max_tool_errors_total,
            seconds=state.elapsed(),
            # The working time, not the whole limit: the rest is kept for the answer.
            timeout=min(state.work_until, self.config.timeout_seconds),
        )

    def _context_tokens(self, state: _RunState) -> int:
        """How big the conversation is right now, including the tool definitions."""
        total = self._tool_definition_tokens + estimate_tokens(state.messages)
        state.usage.context.peak_tokens = max(state.usage.context.peak_tokens, total)
        return total

    # -- one LLM call ------------------------------------------------------

    async def _call_llm(
        self,
        state: _RunState,
        messages: list[dict],
        purpose: str = "agent",
        tool_choice: Any = None,
        tools: list[dict] | None = None,
        response_format: Any = None,
        announce: bool = True,
    ) -> LlmReply:
        """Call the LLM once, with rate limiting and retries for temporary errors.

        ``announce=False`` leaves printing the call to the caller (the loop
        prints it under its step header).

        Permanent errors (auth, bad request, content filter, context length)
        stop the run at once; 429 / 5xx / timeouts are retried with backoff and
        jitter, honouring ``Retry-After``.
        """
        tool_list = self.tool_definitions if tools is None else tools
        estimated = estimate_tokens(messages) + (estimate_tokens(tool_list) if tool_list else 0) + 600
        attempt = 0
        while True:
            reservation = await self.limiter.reserve(estimated)
            started = time.monotonic()
            try:
                reply = await self.adapter.acomplete(
                    messages, tool_list, tool_choice=tool_choice, response_format=response_format
                )
            except LlmError as error:
                self.limiter.settle(reservation, estimated)
                attempt += 1
                if not error.temporary or attempt > self.config.llm_retries:
                    raise
                delay = error.retry_after or min(2 ** attempt + random.random(), 20)
                self.verbose.event(f"LLM error ({error.message}); retry {attempt} in {delay:.1f}s", "red")
                state.debug.warnings.append(
                    {"code": "llm_retry", "attempt": attempt, "message": error.message, "wait_seconds": delay}
                )
                await asyncio.sleep(delay)
                continue
            except Exception as exc:  # pragma: no cover - adapter bug
                self.limiter.settle(reservation, estimated)
                raise classify_llm_error(exc) from exc
            except BaseException:
                # Cancelled - the time limit, or the caller went away.  The slot
                # still has to go back, or the shared limiter loses it for good
                # and, after a few such runs, no call of the service can start.
                self.limiter.settle(reservation, estimated)
                raise

            took = (time.monotonic() - started) * 1000
            self.limiter.settle(reservation, reply.total_tokens or estimated)
            self.limiter.note_headers(reply.rate_limit)
            self._count_call(state, reply, purpose, took, messages, tool_list, announce)
            return reply

    def _count_call(
        self,
        state: _RunState,
        reply: LlmReply,
        purpose: str,
        took_ms: float,
        messages: list[dict],
        tools: list[dict],
        announce: bool = True,
    ) -> None:
        """Add one LLM call to the usage numbers."""
        usage = state.usage
        usage.llm_calls.total += 1
        setattr(usage.llm_calls, purpose, getattr(usage.llm_calls, purpose, 0) + 1)
        usage.tokens.prompt += reply.prompt_tokens
        usage.tokens.completion += reply.completion_tokens
        usage.tokens.total += reply.total_tokens or (reply.prompt_tokens + reply.completion_tokens)
        usage.tokens.reasoning += reply.reasoning_tokens
        usage.tokens.cached_prompt += reply.cached_tokens
        usage.timing_ms["llm"] = usage.timing_ms.get("llm", 0.0) + took_ms
        usage.per_call.append(
            PerCall(
                n=len(usage.per_call) + 1,
                purpose=purpose,
                prompt=reply.prompt_tokens,
                completion=reply.completion_tokens,
                ms=took_ms,
                tool_calls=len(reply.tool_calls),
                cached_prompt=reply.cached_tokens,
            )
        )
        self._add_breakdown(state, messages, tools)
        if state.debug.phases:
            state.debug.phases[-1].llm_calls += 1
        if announce:
            self.verbose.call(purpose, reply, took_ms, len(usage.per_call))

    def _add_breakdown(self, state: _RunState, messages: list[dict], tools: list[dict]) -> None:
        """Estimate where the prompt tokens of this call went.

        The totals in ``usage`` are the provider's own; only this split
        between prompt, tools, schema and history is estimated.
        """
        breakdown = state.usage.token_breakdown
        if tools:
            breakdown.tool_definitions += self._tool_definition_tokens
        for index, message in enumerate(messages):
            role = message.get("role")
            content = message.get("content") or ""
            size = estimate_tokens(content) if content else 0
            if role == "system":
                breakdown.system_prompt += max(0, size - self._schema_tokens)
                breakdown.schema_context += min(size, self._schema_tokens)
            elif role == "tool":
                breakdown.tool_results += size
            elif role == "assistant":
                breakdown.assistant_messages += size + estimate_tokens(message.get("tool_calls") or [])
            elif index == 1:
                breakdown.user_query += size
            elif str(content).startswith("Findings so far"):
                breakdown.compaction_summaries += size
            else:
                breakdown.system_prompt += size

    # -- reading the reply -------------------------------------------------

    @staticmethod
    def _thought_of(reply: LlmReply) -> str | None:
        """The one-line thought from ``next_step``, or the reply text."""
        for call in reply.tool_calls:
            if call.name == "next_step":
                thought = call.arguments.get("thought")
                if thought:
                    return str(thought)
        return (reply.text or "").strip()[:300] or None

    @staticmethod
    def _assistant_message(reply: LlmReply) -> dict:
        """The assistant turn in OpenAI chat format, ready to append."""
        return {
            "role": "assistant",
            "content": reply.text or "",
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": compact_json(call.arguments)},
                }
                for call in reply.tool_calls
            ],
        }

    # -- running the tool calls of one reply --------------------------------

    async def _execute(
        self, state: _RunState, calls: Sequence[ToolCallRequest], step: StepEntry
    ) -> list[tuple[ToolCallRequest, ToolResult]]:
        """Check and run every tool call of one reply, the valid ones together."""
        allowed = set(prompts.PHASES[state.phase].tools) | {"next_step"}
        has_final = any(call.name == "final_answer" for call in calls)
        has_work = any(call.name not in ("final_answer", "next_step") for call in calls)

        prepared: list[tuple[ToolCallRequest, ToolResult | None]] = []
        for call in calls:
            prepared.append((call, self._pre_check(state, call, allowed, has_final and has_work)))

        semaphore = asyncio.Semaphore(self.config.max_parallel_tool_calls)
        runnable = [(index, call) for index, (call, ready) in enumerate(prepared) if ready is None]

        async def run_one(call: ToolCallRequest) -> tuple[ToolResult, float]:
            async with semaphore:
                started = time.monotonic()
                result = await asyncio.to_thread(self.box.run, call.name, call.arguments)
                return result, (time.monotonic() - started) * 1000

        timings: dict[int, float] = {}
        if runnable:
            done = await asyncio.gather(*(run_one(call) for _, call in runnable))
            for (index, _), (result, took) in zip(runnable, done):
                prepared[index] = (prepared[index][0], result)
                timings[index] = took

        parallel = len(runnable) > 1
        if parallel:
            state.usage.parallel.turns_with_parallel_calls += 1
        state.usage.parallel.max_calls_in_one_turn = max(
            state.usage.parallel.max_calls_in_one_turn, len(calls)
        )

        results: list[tuple[ToolCallRequest, ToolResult]] = []
        produced_data = False
        failures = 0
        for index, (call, result) in enumerate(prepared):
            assert result is not None
            took = timings.get(index, 0.0)
            self._count_tool(state, call, result, took)
            self.verbose.tool(call, result, took, parallel and index in timings)
            step.tool_calls.append(
                {
                    "id": call.id,
                    "name": call.name,
                    "args": call.arguments,
                    "status": "ok" if result.ok else "error",
                    "result_id": result.result_id,
                    "result_preview": compact_json(result.for_llm().get("data"))[:200] if result.ok else (result.error.message if result.error else ""),
                    "ms": round(took, 1),
                }
            )
            if result.ok and call.name in DATA_TOOLS:
                produced_data = True
            if not result.ok and call.name in DATA_TOOLS:
                failures += 1
            results.append((call, result))

        if failures and failures == sum(1 for call, _ in results if call.name in DATA_TOOLS):
            state.turns_all_failed += 1
        else:
            state.turns_all_failed = 0
        state.turns_without_data = 0 if produced_data else state.turns_without_data + 1
        return results

    def _pre_check(
        self, state: _RunState, call: ToolCallRequest, allowed: set[str], final_with_others: bool
    ) -> ToolResult | None:
        """Decide before running: reject, block, serve from cache, or go ahead.

        Returns the result to use, or ``None`` when the call should really run.
        """
        # Arguments that were not valid JSON.
        if call.broken:
            return self._reject(
                state, call, "invalid_argument", call.broken,
                hint="send the arguments as a JSON object",
                counts_as_error=True,
            )

        # final_answer must be called alone: anything sent with it runs first,
        # and the model is asked to finish on the next turn (note N4).
        if call.name == "final_answer" and final_with_others:
            state.notes.append(prompts.note("N4"))
            return self._reject(
                state, call, "invalid_argument",
                "final_answer was sent together with other tool calls, so it was not accepted",
                hint="call final_answer alone, after the other results are in",
            )

        # The phase does not allow this tool (note N8).  The tool list sent to
        # the model never changes, so this is checked here, not by sending
        # fewer tools, which would break the prompt cache.
        if call.name not in allowed and call.name in prompts.TOOL_DESCRIPTIONS:
            detail = f"Tool {call.name} is not available in phase {state.phase}; allowed: {', '.join(sorted(allowed))}"
            state.notes.append(prompts.note("N8", detail=detail))
            state.usage.tool_calls.rejected_by_phase += 1
            return self._reject(state, call, "invalid_argument", detail, hint="use one of the allowed tools")

        if call.name not in DATA_TOOLS:
            return None

        # Repeats and duplicates.
        fingerprint = _fingerprint(call.name, call.arguments)
        seen = state.calls.get(fingerprint)
        if seen is None:
            return None
        if seen.code is not None:
            if seen.count >= self.config.max_same_error:
                state.usage.tool_calls.blocked_repeats += 1
                message = prompts.note("N1", code=seen.code)
                self.verbose.event(f"blocked a repeated failing call to {call.name}", "red")
                return self._reject(state, call, "invalid_argument", message, hint="change the arguments or finish")
            return None
        if seen.result is not None:
            state.usage.tool_calls.duplicates += 1
            cached = seen.result.model_copy(deep=True)
            cached.notes = (cached.notes or []) + ["cached result of an identical earlier call"]
            self.verbose.event(f"served {call.name} from cache (identical call)")
            return cached
        return None

    def _reject(
        self,
        state: _RunState,
        call: ToolCallRequest,
        code: str,
        message: str,
        hint: str | None = None,
        counts_as_error: bool = False,
    ) -> ToolResult:
        """Build a refusal result without running the tool."""
        result = ToolResult(ok=False, tool=call.name, error=ToolError(code=code, message=message, hint=hint))
        result.result_id = "-"
        if counts_as_error:
            state.tool_errors += 1
            state.debug.errors.append(
                DebugErrorEntry(
                    iteration=state.iteration, type="tool_format", tool=call.name,
                    args=call.arguments, code=code, message=message, hint=hint,
                )
            )
        return result

    def _count_tool(self, state: _RunState, call: ToolCallRequest, result: ToolResult, took_ms: float) -> None:
        """Update the tool counters and remember this call for the repeat check."""
        counts = state.usage.tool_calls
        if call.name in CONTROL_TOOLS:
            # next_step / final_answer only carry the model's decision: nothing
            # runs, so they are not tool executions (and were never LLM calls).
            counts.control += 1
            return
        counts.total += 1
        entry = counts.by_tool.setdefault(call.name, ToolUsage())
        entry.calls += 1
        entry.ms += took_ms
        state.usage.timing_ms["tools"] = state.usage.timing_ms.get("tools", 0.0) + took_ms

        if result.ok:
            counts.succeeded += 1
        else:
            counts.failed += 1
            entry.errors += 1

        if call.name not in DATA_TOOLS or result.result_id == "-":
            return

        fingerprint = _fingerprint(call.name, call.arguments)
        seen = state.calls.get(fingerprint)
        if result.ok:
            state.calls[fingerprint] = _CallRecord(None, (seen.count + 1) if seen else 1, result)
            return

        code = result.error.code if result.error else "unknown"
        state.calls[fingerprint] = _CallRecord(code, (seen.count + 1) if seen else 1, None)
        state.tool_errors += 1
        state.debug.errors.append(
            DebugErrorEntry(
                iteration=state.iteration,
                type="tool_internal" if code == "internal_error" else "tool_data",
                tool=call.name,
                args=call.arguments,
                code=code,
                message=result.error.message if result.error else "",
                hint=result.error.hint if result.error else None,
                repeat_count=state.calls[fingerprint].count,
                details=result.error.details if result.error else None,
            )
        )
        if result.issues:
            for issue in result.issues:
                state.debug.warnings.append(issue.model_dump(exclude_none=True))

    # -- phases.  The LLM picks; Python checks the move and enforces limits --

    FINAL_CHOICE = {"type": "function", "function": {"name": "final_answer"}}

    _LISTING_MARK = "{{listing}}"
    _LIST_MIN_ROWS = 20  # B10: up to this many rows the model writes the table itself

    def _unshown_records(self, answer: Mapping[str, Any]) -> str | None:
        """The biggest list the run fetched, when the answer shows almost none of it.

        The prompt alone did not make the model pass `listing`: asked for all
        240 transactions of a quarter, it fetched them and sent summaries only.
        Returns "240 records (R3, R4 ...; fields ...)" to name in the note, or
        ``None`` when the answer has a listing, the list was short, or its
        tables already hold that many rows.
        """
        if answer.get("listing"):
            return None
        biggest = self._biggest_fetched_list()
        if biggest is None:
            return None
        if _table_row_count(str(answer.get("answer") or "")) >= self._LIST_MIN_ROWS:
            return None
        return f"{biggest['rows']} records ({biggest['detail']})"

    def _biggest_fetched_list(self) -> dict | None:
        """The query_records list with the most rows fetched, if over the listing size."""
        groups: dict[str, dict[str, Any]] = {}
        for result_id, entry in self.box.evidence.items():
            if entry["tool"] != "query_records" or not entry["result"].ok:
                continue
            rows = (entry["result"].data or {}).get("rows") or []
            if not rows:
                continue
            args = entry["args"] if isinstance(entry["args"], Mapping) else {}
            query = _record_source(args)
            group = groups.setdefault(query, {"ids": [], "rows": 0, "fields": [str(name) for name in rows[0]]})
            group["ids"].append(result_id)
            group["rows"] += len(rows)
        if not groups:
            return None
        biggest = max(groups.values(), key=lambda group: group["rows"])
        if biggest["rows"] <= self._LIST_MIN_ROWS:
            return None
        biggest["detail"] = f"{', '.join(biggest['ids'][:10])}; fields: {', '.join(biggest['fields'][:14])}"
        return biggest

    def _render_listing(self, answer: Mapping[str, Any], state: _RunState | None = None) -> tuple[dict, list[str]]:
        """Write ``final_answer.listing`` into the answer as a table.

        A list of a few hundred records took the model three to four minutes
        to copy out row by row (240 rows: 18,000 tokens, 205 s) and could come
        out with a cell missing.  Python writes the rows from the stored
        query_records results instead - at once, exactly, up to
        ``max_listing_rows``, saying how many there are in all.

        Returns the answer with the table in place of ``{{listing}}`` (or at
        its end), and the problems that kept it from being built.
        """
        listing = answer.get("listing")
        if not isinstance(listing, Mapping) or not listing.get("result_ids"):
            return dict(answer), []
        fields = [str(name) for name in listing.get("fields") or []]
        headers = [str(name) for name in (listing.get("headers") or fields)]
        problems: list[str] = []
        if len(headers) != len(fields):
            problems.append(f"'headers' has {len(headers)} titles for {len(fields)} fields")

        # Pages of one query are put in offset order (parallel pages get their
        # ids in the order they finish); separate queries keep the given order.
        pages: list[tuple[int, int, ToolResult]] = []
        queries: dict[str, int] = {}
        totals: dict[str, int] = {}
        for rid in listing["result_ids"]:
            stored = self.box.evidence.get(str(rid).strip().upper())
            if stored is None or stored["tool"] != "query_records" or not stored["result"].ok:
                problems.append(f"{rid} is not a query_records result of this run")
                continue
            args = stored["args"] if isinstance(stored["args"], Mapping) else {}
            query = _record_source(args)
            order = queries.setdefault(query, len(queries))
            result = stored["result"]
            page_rows = (result.data or {}).get("rows") or []
            totals[query] = max(totals.get(query, 0), result.page.total if result.page else len(page_rows))
            pages.append((order, int(args.get("offset") or 0), result))

        # A record is known by its id fields and the listed fields - not by
        # every field of its row: the same transaction read by two queries
        # that select different fields is still one record.
        def identity(row: Mapping[str, Any]) -> str:
            ids = {key: value for key, value in row.items() if _is_id_name(key)}
            return compact_json([ids, [row.get(name) for name in fields]])

        rows: list[dict] = []
        seen: set[str] = set()
        fetched: dict[str, set[str]] = {}
        for order, _offset, result in sorted(pages, key=lambda page: (page[0], page[1])):
            for row in (result.data or {}).get("rows") or []:
                key = identity(row)
                fetched.setdefault(str(order), set()).add(key)
                if key not in seen:
                    seen.add(key)
                    rows.append(row)
        absent = [name for name in fields if rows and not any(name in row for row in rows)]
        if absent:
            problems.append(
                f"field(s) {', '.join(absent)} are in none of the rows; the rows have: {', '.join(list(rows[0])[:20])}"
            )
        if problems:
            return dict(answer), problems

        # Queries whose rows overlap read the same records (a saved copy, the
        # same filter with other fields): they count once, at the larger total.
        # Queries over separate records (one per portfolio) add up.
        by_order = {order: totals[query] for query, order in queries.items()}
        clusters: list[tuple[set[str], int]] = []
        for order, keys in fetched.items():
            merged_keys, merged_total = set(keys), by_order.get(int(order), 0)
            for other in [cluster for cluster in clusters if cluster[0] & merged_keys]:
                clusters.remove(other)
                merged_keys |= other[0]
                merged_total = max(merged_total, other[1])
            clusters.append((merged_keys, merged_total))
        total = max(sum(cluster_total for _keys, cluster_total in clusters), len(rows))
        shown = rows[: self.config.max_listing_rows]
        if state is not None:
            # The counts in the note below are Python's own, not figures the
            # model made up: the answer check must not send them back.
            state.sub_evidence |= {float(len(shown)), float(total)}
        if shown:
            lines = [
                "| " + " | ".join(_listing_cell(title) for title in headers) + " |",
                "| " + " | ".join("---" for _ in headers) + " |",
            ]
            lines += ["| " + " | ".join(_listing_cell(row.get(name)) for name in fields) + " |" for row in shown]
            table = "\n".join(lines)
        else:
            table = "*No records matched.*"
        if total > len(shown):
            table += (
                f"\n\n*Showing {len(shown)} of {total} records. Narrow the request - one client, one month "
                "or one type - to see the rest.*"
            )
        text = str(answer.get("answer") or "")
        if self._LISTING_MARK in text:
            text = text.replace(self._LISTING_MARK, table, 1)
        else:
            text = text.rstrip() + "\n\n" + table
        rendered = dict(answer)
        rendered["answer"] = text
        return rendered, []

    def _full_data(self, result: ToolResult) -> Any:
        """The data of a result whole, as the toolbox stored it.

        What ``ToolBox.run`` returns is the copy fitted for the LLM, and a
        long final answer - a listing of 80 transactions - is over that size:
        its text came back cut to 400 characters, its key values as stubs.
        The answer itself is read from the stored copy, never the fitted one.
        """
        stored = self.box.evidence.get(result.result_id or "")
        return stored["result"].data if stored else result.data

    async def _advance(
        self,
        state: _RunState,
        results: Sequence[tuple[ToolCallRequest, ToolResult]],
    ) -> bool:
        """Read ``next_step`` / ``final_answer`` and move to the next phase.

        Returns ``True`` when the run is finished.
        """
        final_args: dict | None = None
        step_args: dict | None = None
        step_calls = 0
        for call, result in results:
            if not result.ok:
                continue
            if call.name == "final_answer":
                final_args = self._full_data(result)
            elif call.name == "next_step":
                step_calls += 1
                step_args = self._full_data(result)

        if step_calls > 1:
            state.debug.warnings.append({"code": "two_next_step_calls", "iteration": state.iteration})
            self.verbose.event("two next_step calls in one reply; the last one counts")

        if final_args is not None:
            return await self._accept_answer(state, final_args)

        thought = (step_args or {}).get("thought")
        if thought and state.debug.phases:
            state.debug.phases[-1].thought = str(thought)

        requested = (step_args or {}).get("next_phase")
        if requested is None:
            state.missing_streak += 1
            state.debug.missing_next_step += 1
            if state.missing_streak >= 2:
                state.notes.append(prompts.note("N7"))
            return False

        state.missing_streak = 0
        allowed = self._allowed_next(state)
        if requested not in allowed:
            detail = f"Phase {requested} is not available from {state.phase}; allowed: {', '.join(allowed)}"
            state.notes.append(prompts.note("N8", detail=detail))
            self.verbose.event(detail)
            return False

        await self._enter_phase(state, requested, step_args or {}, chosen_by="llm")
        return state.finished

    def _allowed_next(self, state: _RunState) -> tuple[str, ...]:
        """Where the run may go next, narrowed by the mode and the limits.

        ``mode="single"`` removes ``delegate`` entirely; so does running out
        of delegation rounds, or having a plan refused.
        """
        phase = state.phase
        allowed = prompts.PHASES[phase].next_phases
        if state.delegation_blocked or state.delegation_rounds >= self.config.max_delegation_rounds:
            allowed = tuple(name for name in allowed if name != "delegate")
        if phase == "analyse":
            if self.mode == "single":
                allowed = tuple(name for name in allowed if name != "delegate")
            elif self.mode == "multi":
                allowed = tuple(name for name in allowed if name != "work")
        return allowed

    async def _enter_phase(self, state: _RunState, phase: str, args: Mapping[str, Any], chosen_by: str = "llm") -> None:
        """Run what the new phase needs and set the agent up for the next turn."""
        if phase == "compact":
            state.debug.phases.append(PhaseEntry(phase="compact", chosen_by=chosen_by))
            await self._compact(state, [str(item) for item in (args.get("keep") or [])])
            state.debug.phases.append(PhaseEntry(phase=state.phase, chosen_by="python", thought="back after compaction"))
            return

        if phase == "delegate":
            state.debug.phases.append(PhaseEntry(phase="delegate", chosen_by=chosen_by))
            await self._delegate(state, list(args.get("plan") or []))
            return

        if phase == state.phase:
            return

        state.phase = phase
        state.phase_changed = True
        state.debug.phases.append(PhaseEntry(phase=phase, chosen_by=chosen_by))
        if phase == "finish":
            state.force_tool_choice = self.FINAL_CHOICE

    async def _accept_answer(self, state: _RunState, answer: dict) -> bool:
        """Check the answer against the data, then end the run."""
        answer, listing_problems = self._render_listing(answer, state)
        if listing_problems:
            state.debug.warnings.append({"code": "listing_failed", "problems": listing_problems})
        ok, problems, unsourced = self._verify(answer, state.sub_evidence)
        in_text = self._unsourced_in_text(answer, state)
        if in_text:
            ok = False
            unsourced += in_text
            problems.append("figures in the answer text that no tool returned: " + ", ".join(in_text))
        # A table row with a cell too few puts every value after the gap under
        # the wrong column - a wrong answer to the reader even when each figure
        # is right.  It shares the one retry with the figure check.
        broken_tables = _table_problems(str(answer.get("answer") or ""))
        if broken_tables:
            state.debug.warnings.append({"code": "table_malformed", "problems": broken_tables})
        layout = broken_tables + listing_problems
        # A list was fetched for the answer but neither written nor passed as
        # `listing`: the model dropped the rows (240 fetched, a summary sent).
        unshown = self._unshown_records(answer)
        if unshown:
            state.debug.warnings.append({"code": "records_not_shown", "detail": unshown})
            layout = layout + [f"records not shown: {unshown}"]
        # A re-write takes about as long as writing the answer did; with less
        # working time left than that, the answer is kept as it is.
        took = state.usage.per_call[-1].ms / 1000 if state.usage.per_call else 0.0
        rewrite_fits = state.elapsed() + 1.2 * took <= state.work_until
        if (not ok or layout) and not state.evidence_retry and not rewrite_fits:
            state.debug.warnings.append(
                {"code": "no_time_to_rewrite", "answer_took_seconds": round(took, 1), "problems": problems + layout}
            )
            self.verbose.event("no time left to re-write the answer; it is kept as it is", "red")
        if (not ok or layout) and not state.evidence_retry and rewrite_fits:
            state.evidence_retry = True
            state.rejected_answer = answer
            state.rewrite_pending = True
            if listing_problems:
                state.notes.append(prompts.note("N11", detail="; ".join(listing_problems)[:400]))
            if broken_tables:
                state.notes.append(prompts.note("N10", detail="; ".join(broken_tables)[:400]))
            if unshown:
                state.notes.append(prompts.note("N12", detail=unshown))
            written = _table_row_count(str(answer.get("answer") or ""))
            biggest = None if answer.get("listing") or written <= self._LIST_MIN_ROWS else self._biggest_fetched_list()
            if biggest is not None:
                # A re-write is happening anyway: copying 80 rows out again took
                # 83 s; with `listing` the re-write is the summary alone.
                state.notes.append(prompts.note("N13", rows=written, detail=biggest["detail"]))
            if layout and ok:
                # Only the layout is wrong: no data is needed to fix it.
                state.force_tool_choice = self.FINAL_CHOICE
                self.verbose.event(f"the answer's layout needs fixing: {layout[0]}", "red")
                return False
            if unsourced:
                state.notes.append(prompts.note("N6", value=", ".join(dict.fromkeys(unsourced))[:200]))
            paths = [problem for problem in problems if problem.startswith("evidence path")]
            if paths:
                state.notes.append("; ".join(paths)[:300] + ". Correct those evidence entries or leave them out.")
            # The phase stays open, so a figure can be checked with calculate.
            # Forcing final_answer here left the model to drop the figure or
            # guess another one - and a guessed figure is worse than either.
            if state.phase == "finish":
                state.force_tool_choice = self.FINAL_CHOICE
            self.verbose.event(f"the answer could not be checked: {problems[0]}", "red")
            state.debug.warnings.append({"code": "evidence_check_failed", "problems": problems})
            return False

        state.final_answer = answer
        state.verified = ok
        state.finished = True
        state.stopped_reason = "final_answer"
        if problems:
            state.debug.warnings.append({"code": "evidence_check_failed", "problems": problems})
        return True

    def _verify(
        self, answer: Mapping[str, Any], sub_evidence: set[float] | None = None
    ) -> tuple[bool, list[str], list[str]]:
        """Do the evidence paths exist, and did a tool really return these numbers?

        This is a cheap guard against an answer that looks right but contains a
        number nothing produced.  Every figure in a key value counts, however
        it is written ("INR 10,36,920", "19.5%"), and the numbers the
        sub-agents' tools returned count as returned.

        Returns:
            ``(ok, problems, the figures no tool returned)``.
        """
        problems: list[str] = []
        unsourced: list[str] = []
        for reference in answer.get("evidence") or []:
            if not isinstance(reference, Mapping):
                continue
            path = list(reference.get("path") or [])
            try:
                dataset = self.box.store.get(reference.get("dataset"))
                resolve_path(dataset.data, path)
            except ToolFailure as failure:
                problems.append(f"evidence path {path} does not exist ({failure.message})")

        numbers = self._evidence_numbers() | (sub_evidence or set())
        for item in answer.get("key_values") or []:
            if not isinstance(item, Mapping):
                continue
            for written in _figures_of(item.get("value")):
                value = _written_value(written)
                if value is not None and not _is_one_of(value, numbers, written):
                    unsourced.append(written)
                    problems.append(
                        f"the value {item.get('value')} for {item.get('label')!r} was not returned by any tool"
                    )
        return (not problems, problems, unsourced)

    def _unsourced_in_text(self, answer: Mapping[str, Any], state: _RunState) -> list[str]:
        """Figures written in the answer text that no tool returned.

        The text is what the user reads, so a figure the model worked out in
        its head is caught there too, not only in ``key_values``.  Row
        numbers, years, dates and the question's own numbers are not figures.
        """
        pool = self._evidence_numbers() | state.sub_evidence
        asked = _numbers_in(state.question)
        found: list[str] = []
        for _label, written, in_text in self._stated_numbers(answer):
            if not in_text:
                continue  # key values were checked by _verify
            value = _written_value(written)
            if value is None:
                continue
            # Text often states a size with a direction word - "fell by 5.2%",
            # "a loss of 12,000" - for a tool's -5.2 or -12000.
            if (
                _is_one_of(value, pool, written)
                or _is_one_of(-value, pool, written)
                or _is_one_of(value, asked, written)
                or _looks_like_a_row_number(written, value)
            ):
                continue
            found.append(written)
        return list(dict.fromkeys(found))

    def _evidence_numbers(self) -> set[float]:
        """Every number any tool returned in this run (used by the check above)."""
        found: set[float] = set()
        for produced in self._number_sources():
            found |= produced.computed | produced.read
        return found

    def _number_sources(self) -> list[_Produced]:
        """Each successful data call, split into what it worked out and what it read.

        The split is per tool, because only the tool knows which part of its
        own result is arithmetic:

        * ``calculate`` works out one number; the variables were passed in.
        * ``aggregate`` works out everything except the group keys.
        * ``query_records`` and ``join_records`` work out their ``compute``
          aliases and read the rest.
        * the tools that only look things up work nothing out.
        """
        sources: list[_Produced] = []
        for result_id, entry in self.box.evidence.items():
            result = entry["result"]
            # Only what a data tool returned counts. The stored final_answer
            # must not be allowed to confirm its own numbers.
            if not result.ok or entry["tool"] not in DATA_TOOLS:
                continue
            args = entry.get("args") or {}
            produced = _Produced(result_id=result_id, tool=entry["tool"], args=args, result=result)
            data = result.data
            if produced.tool == "calculate":
                _all_numbers((data or {}).get("result") if isinstance(data, Mapping) else data, produced.computed)
                _all_numbers((data or {}).get("variables") if isinstance(data, Mapping) else None, produced.read)
            elif produced.tool == "aggregate":
                group_keys = {str(name) for name in (args.get("group_by") or [])}
                _numbers_outside(data, group_keys, produced.computed)
                _numbers_at(data, group_keys, produced.read)
            elif produced.tool in ("query_records", "join_records"):
                aliases = {str(name) for name in (args.get("compute") or {})}
                if aliases:
                    _numbers_at(data, aliases, produced.computed)
                _numbers_outside(data, aliases, produced.read)
            else:
                produced.read |= _numbers_in(compact_json(data))
            # The counts beside the data - rows at the path, rows that matched,
            # values used or skipped - are returned by the tool too, so "49 of
            # 126 holdings" read from them is not a figure made up.
            if result.stats is not None:
                _all_numbers(result.stats.model_dump(exclude_none=True), produced.read)
            if result.page is not None:
                produced.read.add(float(result.page.total))
            sources.append(produced)
        return sources

    # -- citations ----------------------------------------------------------

    def _citations(
        self, answer: Mapping[str, Any], question: str = "", sourced: set[float] | None = None
    ) -> list[Citation]:
        """The figures in the answer that were worked out rather than read.

        Both ``key_values`` and the answer text are read, because a computed
        figure often sits in a table the answer builds rather than in the
        key values beside it.  A figure that only ever came from a lookup is
        left out: everything absent from this list is the data as it stands.

        Numbers the question itself contained are skipped.  "the top 5" comes
        back in the answer as a 5 that no tool returned, and calling the
        user's own number AI-generated would be noise.

        ``sourced`` are figures a sub-agent already accounted for.  Its tool
        calls happened in a toolbox of its own, so without this the
        consolidator would report every one of its findings as having no
        source.
        """
        sources = self._number_sources()
        accounted = _numbers_in(question) | (sourced or set())
        groups: dict[str, dict[str, Any]] = {}

        def remember(key: str, produced: _Produced | None, label: str, written: str, value: float) -> None:
            group = groups.setdefault(
                key, {"produced": produced, "labels": [], "values": [], "seen": set()}
            )
            if any(_is_one_of(value, {other}) for other in group["seen"]):
                return  # the same figure, written twice
            group["seen"].add(value)
            group["values"].append(written)
            if label and label not in group["labels"]:
                group["labels"].append(label)

        for label, written, in_text in self._stated_numbers(answer):
            value = _written_value(written)
            if value is None:
                continue
            # In the text a size may stand for a negative result ("fell by 5.2%").
            signs = (value, -value) if in_text else (value,)
            worked_out = next(
                (item for item in sources if any(_is_one_of(sign, item.computed, written) for sign in signs)),
                None,
            )
            if worked_out is not None:
                # A figure produced both by a lookup and by a calculation is
                # called calculated: saying that the other way round is the
                # mistake that costs the reader their trust.
                remember(worked_out.result_id, worked_out, label, written, value)
            elif (
                not any(_is_one_of(sign, item.read, written) for item in sources for sign in signs)
                and not any(_is_one_of(sign, accounted, written) for sign in signs)
                and not (in_text and _looks_like_a_row_number(written, value))
            ):
                remember("", None, label, written, value)

        citations: list[Citation] = []
        for group in groups.values():
            produced = group["produced"]
            citations.append(
                Citation(
                    label=self._citation_label(group["labels"], group["values"], produced),
                    values=group["values"],
                    note=self._citation_note(produced),
                )
            )
        return citations

    @staticmethod
    def _stated_numbers(answer: Mapping[str, Any]) -> list[tuple[str, str, bool]]:
        """Every figure the answer states, as (label, the way it is written, in the text?).

        The key values come first so their labels win over the bare numbers
        found in the text.  A formatted key value ("INR 10,36,920") gives its
        figure; years and the days of written-out dates in the text are left out.
        """
        stated: list[tuple[str, str, bool]] = []
        for item in answer.get("key_values") or []:
            if isinstance(item, Mapping) and item.get("value") is not None:
                label = str(item.get("label") or "")
                stated.extend((label, written, False) for written in _figures_of(item["value"]))
        text = str(answer.get("answer") or "")
        for match in _WRITTEN_NUMBER_RE.finditer(text):
            written = match.group(0)
            if not _is_calendar(text, match.start(), match.end(), written):
                stated.append(("", written, True))
        return stated

    @staticmethod
    def _citation_label(labels: list[str], values: list[str], produced: _Produced | None) -> str:
        """Name the figures: the answer's own label where it covers them.

        A grouped call produces more figures than the answer labels - a table
        of ten totals beside one labelled headline - and borrowing that one
        label for all ten would name the rows wrongly.  There the call itself
        is the honest description.
        """
        if labels and len(labels) >= len(values):
            return ", ".join(labels[:3])
        if produced is None:
            return "Figures with no source"
        if produced.tool == "calculate":
            return str(produced.args.get("expression") or "Calculation")
        if produced.tool == "aggregate":
            metrics = produced.args.get("metrics") or [{}]
            first = metrics[0] if isinstance(metrics[0], Mapping) else {}
            name = str(first.get("expr") or first.get("field") or first.get("alias") or first.get("op") or "Aggregate")
            group_by = produced.args.get("group_by") or []
            return f"{name} by {', '.join(str(key) for key in group_by[:2])}" if group_by else name
        aliases = list(produced.args.get("compute") or {})
        return ", ".join(str(name) for name in aliases[:3]) or produced.tool

    @staticmethod
    def _citation_note(produced: _Produced | None) -> str:
        """One line on how the figures were worked out."""
        if produced is None:
            return "AI-generated: not returned by any tool"

        if produced.tool == "calculate":
            how = str(produced.args.get("expression") or "")
            variables = produced.args.get("variables") or {}
            if isinstance(variables, Mapping) and variables:
                inputs = ", ".join(f"{name}={value}" for name, value in list(variables.items())[:4])
                how = f"{how} where {inputs}"
        elif produced.tool == "aggregate":
            parts = []
            for metric in produced.args.get("metrics") or []:
                if not isinstance(metric, Mapping):
                    continue
                subject = metric.get("expr") or metric.get("field")
                part = f"{metric.get('op')} of {subject}" if subject else str(metric.get("op"))
                if metric.get("where"):
                    part += " (filtered)"
                if metric.get("percent_of_total"):
                    part += " as % of total"
                parts.append(part)
            how = ", ".join(parts[:3]) or "aggregate"
            group_by = produced.args.get("group_by") or []
            if group_by:
                how += " grouped by " + ", ".join(str(name) for name in group_by[:3])
            used = getattr(produced.result.stats, "values_used", None) if produced.result.stats else None
            if used is not None:
                how += f", {used} values"
            compute = produced.args.get("compute") or {}
            if isinstance(compute, Mapping) and compute:
                how += "; " + ", ".join(f"{name} = {expression}" for name, expression in list(compute.items())[:2])
        else:
            compute = produced.args.get("compute") or {}
            how = ", ".join(f"{name} = {expression}" for name, expression in list(compute.items())[:3])
            how = how or produced.tool

        if len(how) > 160:
            how = how[:157] + "..."
        return f"AI-calculated: {how} ({produced.tool}, {produced.result_id})"

    # -- a plain text reply with no tool call -------------------------------

    async def _handle_plain_text(self, state: _RunState, reply: LlmReply) -> bool:
        """Deal with a model that answered in words instead of calling a tool."""
        text = (reply.text or "").strip()
        state.messages.append({"role": "assistant", "content": text})

        if state.usage.tool_calls.succeeded == 0 and state.iteration == 1:
            # Nothing was fetched yet, so this is an answer such as "the data
            # does not cover that". It is accepted as it is, with no retry.
            state.final_answer = {"answer": text or "The model returned an empty reply."}
            state.debug.answer_format = "plain_text"
            state.verified = False
            state.finished = True
            state.stopped_reason = "final_answer"
            return True

        if not state.text_retry:
            state.text_retry = True
            state.notes.append(prompts.note("N9"))
            state.force_tool_choice = self.FINAL_CHOICE
            state.debug.answer_format = "final_answer_after_retry"
            self.verbose.event("the reply had no tool call; asking again for final_answer")
            return False

        state.final_answer = {"answer": text or "The model returned an empty reply."}
        state.debug.answer_format = "plain_text"
        state.verified = False
        state.finished = True
        state.stopped_reason = "final_answer"
        return True

    # -- hard limits: the only place Python overrules the LLM ---------------

    async def _check_limits(self, state: _RunState) -> None:
        """Step in only where the run would otherwise break or never end."""
        if state.finished:
            return

        context = self._context_tokens(state)
        # Not while the model is about to re-write its answer: the long answer
        # itself is what filled the context, the re-write needs the results as
        # they are, and map-reduce over them took minutes (three calls of
        # 90-120 s on a 240-row listing) - long enough to run out of time.
        if context >= self.config.context_budget_tokens and not state.rewrite_pending:
            self._record_override(state, "compact", f"context reached {context} tokens")
            await self._compact(state, [])
            return

        limit_reason = None
        if state.tool_errors >= self.config.max_tool_errors_total:
            limit_reason = f"{state.tool_errors} tool errors (limit {self.config.max_tool_errors_total})"
            state.stopped_reason = "error_limit"
        elif state.turns_all_failed >= 3:
            limit_reason = "three turns in a row where every tool call failed"
            state.stopped_reason = "error_limit"
        elif state.turns_without_data >= 3:
            limit_reason = "three turns in a row with no new data"
            state.stopped_reason = "no_progress"
        elif state.usage.tool_calls.duplicates > self.config.max_duplicate_calls:
            limit_reason = f"{state.usage.tool_calls.duplicates} identical calls"
            state.stopped_reason = "no_progress"

        if limit_reason and state.phase != "finish":
            self._record_override(state, "finish", limit_reason)
            state.phase = "finish"
            state.phase_changed = True
            state.force_tool_choice = self.FINAL_CHOICE
            state.status = "partial"
            state.messages.append({"role": "user", "content": prompts.forced_finish_prompt(limit_reason)})

    def _record_override(self, state: _RunState, phase: str, reason: str) -> None:
        """Note that Python, not the LLM, chose this phase.

        Recorded in ``result.debug.overrides`` so a run that was cut short
        can be told apart from one that finished on its own.
        """
        state.debug.overrides.append(
            {"iteration": state.iteration, "from": state.phase, "forced": phase, "reason": reason}
        )
        state.debug.phases.append(PhaseEntry(phase=phase, chosen_by="limit", thought=reason))
        self.verbose.event(f"forced {phase}: {reason}", "red")

    async def _forced_finish(self, state: _RunState, reason: str) -> None:
        """One last call with tools turned off except ``final_answer``.

        Restricting it with ``tool_choice`` rather than a shorter tool list
        keeps the prompt cache intact.
        """
        if state.final_answer is not None:
            return
        state.status = "partial"
        payload = state.messages + [{"role": "user", "content": prompts.forced_finish_prompt(reason)}]
        try:
            reply = await self._call_llm(state, payload, purpose="final", tool_choice=self.FINAL_CHOICE)
        except LlmError as error:
            state.debug.errors.append(
                DebugErrorEntry(iteration=state.iteration, type="llm", message=error.message)
            )
            self._answer_from_evidence(state, reason)
            return

        for call in reply.tool_calls:
            if call.name == "final_answer":
                result = self.box.run("final_answer", call.arguments)
                if result.ok:
                    state.final_answer, _ = self._render_listing(self._full_data(result), state)
                    ok, _problems, _unsourced = self._verify(state.final_answer, state.sub_evidence)
                    state.verified = ok
                    state.finished = True
                    return
        if (reply.text or "").strip():
            state.final_answer = {"answer": reply.text.strip()}
            state.debug.answer_format = "plain_text"
            state.finished = True
            return
        self._answer_from_evidence(state, reason)

    async def _finish_late(self, state: _RunState, reason: str, allow_llm: bool = True) -> None:
        """Write the final answer after the work stopped early.

        The time left includes the reserve no step may use, so the model gets
        one call to write its answer from what it found - with only
        ``final_answer`` allowed.  When no LLM call can be made, or it does not
        arrive in time, the answer is built from the stored results instead.
        Never runs past ``timeout_seconds``.
        """
        if state.rejected_answer is not None:
            # The model already wrote a whole answer and was asked to fix one
            # detail of it; a rushed answer now would be worse than that one.
            state.final_answer = state.rejected_answer
            state.verified = False
            state.status = "partial"
            state.finished = True
            state.debug.answer_format = "answer_kept_before_rewrite"
            self.verbose.event(f"{reason}; the answer written before the re-write is kept", "red")
            return
        self._close_open_tool_calls(state)
        self._report_finished_tasks(state)
        remaining = self.config.timeout_seconds - state.elapsed()
        if allow_llm and remaining >= 2.0:
            self.verbose.event(f"writing the final answer ({reason}); {remaining:.0f}s left", "red")
            told = reason
            if remaining < 45:
                # A detailed answer takes a model 20-40 s to write; with less
                # time left it would be cut off and the user would get raw tool
                # results instead.  A short one fits.
                told = (
                    f"{reason}; about {remaining:.0f} seconds are left, so keep the answer short: "
                    "the direct answer and its key figures, with at most one small table"
                )
            try:
                await asyncio.wait_for(self._forced_finish(state, told), timeout=remaining)
            except asyncio.TimeoutError:
                state.debug.errors.append(
                    DebugErrorEntry(
                        iteration=state.iteration, type="timeout",
                        message="the final answer did not arrive within the time limit",
                    )
                )
        if state.final_answer is None:
            self._answer_from_evidence(state, reason)

    @staticmethod
    def _close_open_tool_calls(state: _RunState) -> None:
        """Give every tool call of the last reply a result, after a cut in the middle of it.

        The final answer is written from this history, and a provider refuses
        a history in which a tool call has no result.
        """
        for index in range(len(state.messages) - 1, -1, -1):
            message = state.messages[index]
            if message.get("role") == "tool":
                continue
            if message.get("role") == "assistant" and message.get("tool_calls"):
                answered = {later.get("tool_call_id") for later in state.messages[index + 1 :]}
                for call in message["tool_calls"]:
                    if call.get("id") in answered:
                        continue
                    name = (call.get("function") or {}).get("name")
                    state.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id"),
                            "name": name,
                            "content": compact_json(
                                {
                                    "ok": False,
                                    "tool": name,
                                    "error": {
                                        "code": "not_run",
                                        "message": "the run stopped before this call finished",
                                        "hint": "answer from the results you already have",
                                    },
                                }
                            ),
                        }
                    )
            return

    def _report_finished_tasks(self, state: _RunState) -> None:
        """Sub-tasks that finished before a cut in the middle of delegating.

        Their findings reach the final answer instead of being lost with the cut.
        """
        unsent = [task for task in state.sub_results[state.findings_sent :] if (task.response or "").strip()]
        if not unsent:
            return
        text = "\n".join(
            f"[task {number}] status: {task.status}\n  answer: {task.response}\n"
            f"  key values: {compact_json((task.answer or {}).get('key_values') or [])}"
            for number, task in enumerate(unsent, start=state.findings_sent + 1)
        )
        state.messages.append({"role": "user", "content": prompts.consolidate_input(state.question, text)})
        state.findings_sent = len(state.sub_results)

    def _answer_from_evidence(self, state: _RunState, reason: str) -> None:
        """Build an answer from the stored results when no LLM call is possible.

        Nothing is invented: it reports what was found and why it stopped
        The evidence store is never shrunk, so this is always possible.
        """
        found = [
            f"{entry['result'].result_id} ({entry['tool']}): {compact_json(entry['result'].data)[:200]}"
            for entry in self.box.evidence.values()
            if entry["result"].ok and entry["tool"] in DATA_TOOLS
        ][-5:]
        text = f"I could not finish the answer: {reason}."
        if found:
            text += " What the tools returned so far:\n- " + "\n- ".join(found)
        finished_tasks = [task for task in state.sub_results if (task.response or "").strip()]
        if finished_tasks:
            # Sub-agents that finished before the stop did real work; their
            # answers are kept rather than thrown away with the run.
            text += "\nWhat the finished sub-tasks found:\n- " + "\n- ".join(
                task.response.strip()[:400] for task in finished_tasks[:6]
            )
        state.final_answer = {
            "answer": text,
            "unavailable": [{"what": state.question, "reason": reason}],
        }
        state.status = "partial"
        state.verified = False
        state.finished = True

    # -- compaction ---------------------------------------------------------

    async def _compact(self, state: _RunState, keep: Sequence[str]) -> None:
        """Shrink the history with map-reduce, losing no numbers.

        Free clean-up first (drop exact duplicates and errors that were
        fixed later, no LLM needed).  If that is not enough, the older
        turns are split into chunks, one LLM call per chunk pulls out the
        facts, and the facts are merged.  The last two turns, the system
        prompt, the schema and the question are always kept as they are.
        """
        before = self._context_tokens(state)
        blocks = _split_blocks(state.messages)
        freed = _free_cleanup(blocks)
        if freed:
            state.messages = _join_blocks(state.messages, blocks)
            self.verbose.event(f"compaction: removed {freed} repeated or fixed-up block(s) for free")

        after_free = self._context_tokens(state)
        if after_free <= self.config.compaction_target_tokens:
            state.usage.context.compactions += 1
            state.usage.context.tokens_before_after.append([before, after_free])
            return

        keep_ids = {str(item).upper() for item in keep}
        protected, shrinkable = _choose_blocks(blocks, keep_ids, keep_last=2)
        if not shrinkable:
            state.usage.context.compactions += 1
            state.usage.context.tokens_before_after.append([before, after_free])
            return

        chunks = _chunk_blocks(shrinkable, self.config.map_chunk_tokens)
        facts: list[dict] = []
        dead_ends: list[str] = []
        kept_raw: list[dict] = []

        async def map_one(chunk_blocks: list[dict], text: str) -> None:
            parsed = await self._json_call(
                state,
                prompts.map_prompt(state.question, text),
                purpose="compaction",
                expected=("facts", "dead_ends"),
            )
            if parsed is None:
                # The model could not give usable JSON for this chunk, so keep
                # the chunk unshrunk.  Losing data is worse than a big context.
                for block in chunk_blocks:
                    kept_raw.extend(block["messages"])
                state.debug.errors.append(
                    DebugErrorEntry(
                        iteration=state.iteration,
                        type="compaction",
                        message="the map reply was not valid JSON twice; this part was kept unshrunk",
                    )
                )
                return
            facts.extend(item for item in (parsed.get("facts") or []) if isinstance(item, dict))
            dead_ends.extend(str(item) for item in (parsed.get("dead_ends") or []))

        await asyncio.gather(*(map_one(group, text) for group, text in chunks))

        facts = _dedupe_facts(facts)
        if estimate_tokens(facts) > self.config.map_chunk_tokens:
            reduced = await self._json_call(
                state,
                prompts.reduce_prompt(state.question, compact_json(facts)),
                purpose="compaction",
                expected=("facts",),
            )
            if reduced and reduced.get("facts"):
                facts = _dedupe_facts([item for item in reduced["facts"] if isinstance(item, dict)])

        facts = self._check_numbers(state, facts)

        summary = prompts.note(
            "N5",
            result_ids=", ".join(sorted({str(fact.get("source")) for fact in facts if fact.get("source")})) or "earlier results",
            findings="\n".join(
                f"- {fact.get('fact', '')}"
                + (f" = {fact.get('value')}" if fact.get("value") not in (None, "") else "")
                + (f" [{fact.get('source')}]" if fact.get("source") else "")
                for fact in facts
            )
            or "- (nothing could be extracted)",
        )
        if dead_ends:
            summary += "\nTried and led nowhere: " + "; ".join(dict.fromkeys(dead_ends))

        head = state.messages[:2]
        tail = [message for block in protected for message in block["messages"]]
        state.messages = head + kept_raw + [{"role": "user", "content": summary}] + tail

        after = self._context_tokens(state)
        state.usage.context.compactions += 1
        state.usage.context.tokens_before_after.append([before, after])
        self.verbose.event(f"compaction: {before} -> {after} tokens, {len(facts)} fact(s) kept")

    async def _json_call(
        self, state: _RunState, prompt: str, purpose: str, expected: Sequence[str]
    ) -> dict | None:
        """One LLM call that must answer with JSON; one retry, then give up."""
        messages = [{"role": "user", "content": prompt}]
        if state.now is not None:
            messages.insert(0, {"role": "system", "content": "Current date and time: " + prompts.now_line(state.now)})
        for attempt in range(2):
            try:
                reply = await self._call_llm(
                    state,
                    messages,
                    purpose=purpose,
                    tools=[],
                    response_format={"type": "json_object"},
                )
            except LlmError as error:
                state.debug.errors.append(
                    DebugErrorEntry(iteration=state.iteration, type="compaction", message=error.message)
                )
                return None
            parsed = extract_json_object(reply.text)
            if isinstance(parsed, dict) and any(key in parsed for key in expected):
                return parsed
            if attempt == 0:
                messages = messages + [
                    {"role": "assistant", "content": reply.text or ""},
                    {
                        "role": "user",
                        "content": "That was not valid JSON of the required shape. Reply with JSON only, "
                        f"containing the keys: {', '.join(expected)}.",
                    },
                ]
        return None

    def _check_numbers(self, state: _RunState, facts: list[dict]) -> list[dict]:
        """Every number in a fact must appear in its source result.

        A number that does not match is replaced by the raw snippet of the
        source, so compaction can never quietly change a value.
        """
        checked: list[dict] = []
        for fact in facts:
            source = str(fact.get("source") or "").upper()
            entry = self.box.evidence.get(source)
            text = f"{fact.get('fact', '')} {fact.get('value', '')}"
            numbers = re.findall(r"-?\d[\d,]*(?:\.\d+)?", text)
            if not numbers or entry is None:
                checked.append(fact)
                continue
            source_text = compact_json(entry["result"].data)
            source_numbers = _numbers_in(source_text)
            bad = []
            for raw in numbers:
                value = to_number(raw)
                if value.status != "ok":
                    continue
                if not _is_one_of(float(value.value), source_numbers):
                    bad.append(raw)
            if bad:
                checked.append(
                    {
                        "fact": f"(numbers could not be confirmed, raw result kept) {fact.get('fact', '')}",
                        "value": source_text[:300],
                        "source": source,
                    }
                )
                state.debug.warnings.append(
                    {"code": "compaction_number_mismatch", "source": source, "numbers": bad}
                )
            else:
                checked.append(fact)
        return checked

    # -- delegation: split the question across sub-agents -------------------

    async def _delegate(self, state: _RunState, plan: list[Any]) -> None:
        """Run the plan's tasks as sub-agents in waves, then consolidate."""
        tasks = [dict(task) for task in plan if isinstance(task, Mapping)]
        problem = self._check_plan(tasks)
        if problem:
            # One retry with the error shown, then stay in work.  A plan that
            # is wrong twice is not worth a third LLM call.
            state.bad_plans += 1
            state.debug.warnings.append({"code": "invalid_plan", "problem": problem, "attempt": state.bad_plans})
            self.verbose.event(f"plan refused: {problem}", "red")
            if state.bad_plans >= 2:
                state.notes.append(
                    f"The plan could not be used again ({problem}). Carry on in work with the tools yourself; "
                    "delegate is no longer available."
                )
                state.delegation_blocked = True
            else:
                state.notes.append(
                    f"The plan could not be used: {problem}. Send a corrected plan, or carry on in work."
                )
            return

        state.delegation_rounds += 1
        state.debug.plan = tasks
        waves = _waves(tasks)
        # Findings travel between agents as structured values, not free text,
        # so numbers move between them exactly rather than through prose.
        findings: dict[str, dict] = {}
        reports: list[dict] = []
        earlier_rounds = list(state.debug.tasks or [])
        order = {task["id"]: index for index, task in enumerate(tasks)}

        def publish() -> None:
            # Report the tasks in plan order, not in the order they finished,
            # so the same question gives the same output every time.  Written
            # to the run state after every wave, so a run stopped by the time
            # limit still has what its finished tasks found.
            reports.sort(key=lambda item: order.get(item["id"], 99))
            state.debug.tasks = earlier_rounds + reports

        for wave in waves:
            runnable = []
            for task in wave:
                blocked = [
                    parent for parent in task.get("depends_on", [])
                    if findings.get(parent, {}).get("status") not in ("success", "partial")
                ]
                if blocked:
                    # A task whose input failed is skipped and the consolidator
                    # is told, so the answer can say what is missing.
                    reason = f"skipped because task(s) {', '.join(blocked)} did not succeed"
                    findings[task["id"]] = {"status": "skipped", "answer": reason}
                    reports.append({"id": task["id"], "status": "skipped", "answer": reason})
                    self.verbose.event(f"task {task['id']}: {reason}", "red")
                    continue
                runnable.append(task)

            if not runnable:
                continue
            # A sub-agent gets the working time that is left - not a full time
            # limit of its own, which would outlast this run and take every
            # finished task down with it.  The reserve after it is for the
            # consolidated answer; the small margin (5%, at most 2 s) lets
            # their findings reach the history before the working time ends.
            margin = min(2.0, self.config.timeout_seconds * 0.05)
            budget = state.work_until - state.elapsed() - margin
            if budget <= 1.0:
                reason = "skipped because not enough time was left in the run"
                for task in runnable:
                    findings[task["id"]] = {"status": "skipped", "answer": reason}
                    reports.append({"id": task["id"], "status": "skipped", "answer": reason})
                self.verbose.event(f"{len(runnable)} task(s) {reason}", "red")
                publish()
                continue
            self.verbose.event(f"running {len(runnable)} task(s) in parallel: {', '.join(t['id'] for t in runnable)}")
            outcomes = await asyncio.gather(
                *(self._run_task(state, task, findings, budget) for task in runnable), return_exceptions=True
            )
            for task, outcome in zip(runnable, outcomes):
                if isinstance(outcome, BaseException):
                    findings[task["id"]] = {"status": "failed", "answer": str(outcome)}
                    reports.append({"id": task["id"], "status": "failed", "answer": str(outcome)})
                    continue
                state.sub_results.append(outcome)
                findings[task["id"]] = {
                    "status": outcome.status,
                    "answer": outcome.response,
                    "key_values": (outcome.answer or {}).get("key_values"),
                    "evidence": (outcome.answer or {}).get("evidence"),
                }
                reports.append({"id": task["id"], "sub_question": task["sub_question"], **findings[task["id"]]})
            publish()

        publish()

        state.findings_sent = len(state.sub_results)
        state.messages.append(
            {
                "role": "user",
                "content": prompts.consolidate_input(
                    state.question,
                    "\n".join(
                        f"[{report['id']}] {report.get('sub_question', '')}\n"
                        f"  status: {report.get('status')}\n"
                        f"  answer: {report.get('answer')}\n"
                        f"  key values: {compact_json(report.get('key_values') or [])}"
                        for report in reports
                    ),
                ),
            }
        )
        state.phase = "consolidate"
        state.phase_changed = True
        state.debug.phases.append(PhaseEntry(phase="consolidate", chosen_by="python"))

    def _check_plan(self, tasks: list[dict]) -> str | None:
        """Is the plan usable? (known datasets, unique ids, no circular waits)"""
        if not tasks:
            return "the plan is empty"
        if len(tasks) > self.config.max_datasets:
            return f"too many tasks ({len(tasks)})"
        known = set(self.box.store.names)
        ids: set[str] = set()
        for task in tasks:
            task_id = str(task.get("id") or "")
            if not task_id or task_id in ids:
                return f"task id {task_id!r} is missing or used twice"
            ids.add(task_id)
            if not task.get("sub_question"):
                return f"task {task_id} has no sub_question"
            unknown = [name for name in (task.get("datasets") or []) if name not in known]
            if unknown:
                return f"task {task_id} names unknown dataset(s): {', '.join(unknown)} (known: {', '.join(sorted(known))})"
            if not task.get("datasets"):
                return f"task {task_id} names no dataset"
        for task in tasks:
            for parent in task.get("depends_on", []) or []:
                if parent not in ids:
                    return f"task {task['id']} waits for unknown task {parent!r}"
        if _waves(tasks) is None:
            return "the tasks depend on each other in a circle"
        return None

    async def _run_task(
        self, state: _RunState, task: Mapping[str, Any], findings: Mapping[str, dict], timeout: float
    ) -> JsonAgentResult:
        """Run one sub-agent over the datasets of its task.

        Each sub-agent builds its own toolbox and its own context, and only
        its findings travel back; the consolidator never sees raw data.  It
        reuses this run's datasets, schema and index included, and it gets
        ``timeout`` seconds - what this run has left for it.
        """
        upstream = "\n".join(
            f"[{parent}] {findings.get(parent, {}).get('answer', '')} "
            f"key values: {compact_json(findings.get(parent, {}).get('key_values') or [])}"
            for parent in task.get("depends_on", []) or []
        )
        subset = {name: self.box.store.datasets[name] for name in task["datasets"]}
        sub_agent = JsonAgent(
            self.adapter,
            datasets=subset,
            verbose=self._verbose_level,
            config=self.config.model_copy(update={"timeout_seconds": timeout}),
            limiter=self.limiter,
            name=f"task-{task['id']}",
            sub_question=str(task["sub_question"]),
            upstream_findings=upstream or None,
            instructions=self.instructions,
        )
        # The sub-agent is told the time the user's question was received,
        # not the time it happens to start.
        result = await sub_agent.arun(str(task["sub_question"]), now=state.now)
        self._merge_usage(state, result.usage, label=f"task-{task['id']}")
        state.sub_evidence |= result._evidence
        return result

    def _merge_usage(self, state: _RunState, other: Usage, label: str = "sub-agent") -> None:
        """Add a sub-agent's numbers to this run's totals.

        Its LLM calls are listed in ``per_call`` as well, and counted in the
        phase that ran it, so the per-call list, the phases and the total all
        give the same number of LLM calls.
        """
        usage = state.usage
        usage.llm_calls.sub_agents += other.llm_calls.total
        usage.llm_calls.total += other.llm_calls.total
        usage.tokens.prompt += other.tokens.prompt
        usage.tokens.completion += other.tokens.completion
        usage.tokens.total += other.tokens.total
        usage.tokens.reasoning += other.tokens.reasoning
        usage.tokens.cached_prompt += other.tokens.cached_prompt
        usage.tool_calls.total += other.tool_calls.total
        usage.tool_calls.succeeded += other.tool_calls.succeeded
        usage.tool_calls.failed += other.tool_calls.failed
        usage.tool_calls.control += other.tool_calls.control
        for entry in other.per_call:
            usage.per_call.append(
                entry.model_copy(update={"n": len(usage.per_call) + 1, "purpose": f"{label}: {entry.purpose} #{entry.n}"})
            )
        if state.debug.phases:
            state.debug.phases[-1].llm_calls += other.llm_calls.total
        for name, entry in other.tool_calls.by_tool.items():
            mine = usage.tool_calls.by_tool.setdefault(name, ToolUsage())
            mine.calls += entry.calls
            mine.errors += entry.errors
            mine.ms += entry.ms
        usage.timing_ms["llm"] = usage.timing_ms.get("llm", 0.0) + other.timing_ms.get("llm", 0.0)
        usage.timing_ms["tools"] = usage.timing_ms.get("tools", 0.0) + other.timing_ms.get("tools", 0.0)

    # -- the result ---------------------------------------------------------

    def _all_citations(self, state: _RunState, answer: Mapping[str, Any]) -> list[Citation]:
        """This agent's citations, plus the ones its sub-agents reported.

        A delegating run works most of its numbers out in the sub-agents, whose
        tool calls live in a toolbox of their own, so their citations have to
        be carried up the same way their usage is.
        """
        sourced: set[float] = set(state.sub_evidence)
        for task in state.sub_results:
            sourced |= _numbers_in(str(task.response or ""))
            for _label, written, _in_text in self._stated_numbers(task.answer or {}):
                value = _written_value(written)
                if value is not None:
                    sourced.add(value)
            for item in task.citations:
                for written in item.values:
                    value = _written_value(written)
                    if value is not None:
                        sourced.add(value)

        citations = self._citations(answer, state.question, sourced) if answer else []
        seen = {(item.label, item.note, tuple(item.values)) for item in citations}
        for task in state.sub_results:
            for item in task.citations:
                key = (item.label, item.note, tuple(item.values))
                if key not in seen:
                    seen.add(key)
                    citations.append(item)
        return citations

    def _build_result(self, state: _RunState) -> JsonAgentResult:
        """Turn the run state into the object the caller gets."""
        answer = state.final_answer or {}
        response = state.response_override or str(answer.get("answer") or "").strip()
        if not response:
            response = "The run ended without an answer."
            state.status = "partial" if state.status == "success" else state.status

        usage = state.usage
        usage.timing_ms["total"] = state.elapsed() * 1000
        usage.timing_ms = {key: round(value, 1) for key, value in usage.timing_ms.items()}
        # Steps that got a reply. A step cut off by the time limit before its
        # LLM call answered had been counted, so "steps 4" sat over 3 steps.
        usage.iterations = len(state.debug.steps)
        usage.rate_limit_waits = self.limiter.waits
        usage.rate_limit_wait_seconds = round(self.limiter.wait_seconds, 2)
        if self.config.price_per_1k_prompt_tokens is not None:
            usage.cost = round(
                usage.tokens.prompt / 1000 * self.config.price_per_1k_prompt_tokens
                + usage.tokens.completion / 1000 * (self.config.price_per_1k_completion_tokens or 0),
                6,
            )
        self.verbose.usage(usage)

        # verified covers the text the user reads as well as key_values.
        unsourced = self._unsourced_in_text(answer, state) if state.verified and answer else []
        if unsourced:
            state.debug.warnings.append({"code": "unsourced_figures_in_text", "values": unsourced[:10]})

        result = JsonAgentResult(
            response=response,
            status=state.status,
            stopped_reason=state.stopped_reason,
            answer=answer or None,
            verified=state.verified and not unsourced,
            citations=self._all_citations(state, answer),
            usage=usage,
            debug=state.debug,
            messages=state.messages if self.config.return_messages else None,
            tasks=state.sub_results or None,
        )
        result._evidence = self._evidence_numbers() | state.sub_evidence
        return result


# ---------------------------------------------------------------------------
# 4. Helpers for compaction
# ---------------------------------------------------------------------------


def _split_blocks(messages: list[dict]) -> list[dict]:
    """Group the history into blocks that must stay together.

    One assistant message and its tool results are one block, because the API
    refuses a tool call without its result.
    """
    blocks: list[dict] = []
    index = 2  # the system prompt and the question are never part of a block
    while index < len(messages):
        message = messages[index]
        if message.get("role") == "assistant":
            block = {"messages": [message], "ids": [], "calls": [], "ok": False}
            index += 1
            while index < len(messages) and messages[index].get("role") == "tool":
                block["messages"].append(messages[index])
                index += 1
            for call in message.get("tool_calls") or []:
                block["calls"].append((call["function"]["name"], call["function"]["arguments"]))
            for tool_message in block["messages"][1:]:
                try:
                    payload = json.loads(tool_message.get("content") or "{}")
                except Exception:
                    continue
                if payload.get("result_id"):
                    block["ids"].append(str(payload["result_id"]))
                if payload.get("ok"):
                    block["ok"] = True
            blocks.append(block)
        else:
            blocks.append({"messages": [message], "ids": [], "calls": [], "ok": True})
            index += 1
    return blocks


def _join_blocks(messages: list[dict], blocks: list[dict]) -> list[dict]:
    """Rebuild the message list from the blocks that are left."""
    return messages[:2] + [message for block in blocks for message in block["messages"]]


def _free_cleanup(blocks: list[dict]) -> int:
    """Remove exact repeats and errors that were fixed later, with no LLM.

    Tried before map-reduce, because it is free and often enough.
    """
    seen_calls: dict[tuple, int] = {}
    successful: set[tuple] = set()
    for block in blocks:
        if block["ok"]:
            for call in block["calls"]:
                successful.add(call)

    removed = 0
    keep: list[dict] = []
    for block in blocks:
        signature = tuple(block["calls"])
        if signature and signature in seen_calls:
            removed += 1
            continue
        if signature and not block["ok"] and all(call in successful for call in block["calls"]):
            removed += 1
            continue
        if signature:
            seen_calls[signature] = 1
        keep.append(block)
    blocks[:] = keep
    return removed


def _choose_blocks(blocks: list[dict], keep_ids: set[str], keep_last: int) -> tuple[list[dict], list[dict]]:
    """Split the blocks into the ones to keep as they are and the ones to shrink."""
    protected: list[dict] = []
    shrinkable: list[dict] = []
    tail_start = max(0, len(blocks) - keep_last)
    for index, block in enumerate(blocks):
        if index >= tail_start or any(result_id.upper() in keep_ids for result_id in block["ids"]):
            protected.append(block)
        else:
            shrinkable.append(block)
    return protected, shrinkable


def _chunk_blocks(blocks: list[dict], chunk_tokens: int) -> list[tuple[list[dict], str]]:
    """Cut the old blocks into chunks of about ``chunk_tokens`` for the map step."""
    chunks: list[tuple[list[dict], str]] = []
    current: list[dict] = []
    text_parts: list[str] = []
    size = 0
    for block in blocks:
        rendered = "\n".join(
            f"{message.get('role')}: {message.get('content') or compact_json(message.get('tool_calls') or [])}"
            for message in block["messages"]
        )
        block_size = estimate_tokens(rendered)
        if current and size + block_size > chunk_tokens:
            chunks.append((current, "\n".join(text_parts)))
            current, text_parts, size = [], [], 0
        current.append(block)
        text_parts.append(rendered)
        size += block_size
    if current:
        chunks.append((current, "\n".join(text_parts)))
    return chunks


def _dedupe_facts(facts: list[dict]) -> list[dict]:
    """Remove facts that say exactly the same thing."""
    seen: set[tuple] = set()
    out: list[dict] = []
    for fact in facts:
        marker = (str(fact.get("fact", "")).strip().lower(), str(fact.get("value", "")), str(fact.get("source", "")))
        if marker in seen:
            continue
        seen.add(marker)
        out.append(fact)
    return out


def _waves(tasks: list[dict]) -> list[list[dict]] | None:
    """Group the tasks into waves that can run at the same time.

    Returns ``None`` when the tasks wait for each other in a circle.
    """
    remaining = {str(task["id"]): task for task in tasks}
    done: set[str] = set()
    waves: list[list[dict]] = []
    while remaining:
        ready = [
            task for task_id, task in remaining.items()
            if all(str(parent) in done for parent in (task.get("depends_on") or []))
        ]
        if not ready:
            return None
        waves.append(ready)
        for task in ready:
            done.add(str(task["id"]))
            remaining.pop(str(task["id"]))
    return waves


# ---------------------------------------------------------------------------
# 5. The two functions most callers use
# ---------------------------------------------------------------------------


def create_json_agent(
    llm: Any,
    data: Any = None,
    *,
    datasets: Mapping[str, Any] | None = None,
    verbose: bool | int = False,
    model: str | None = None,
    config: JsonAgentConfig | None = None,
    **options: Any,
) -> JsonAgent:
    """Build an agent over ``data``.

    Args:
        llm: the model object: a LangChain chat model, an OpenAI-style client,
            or anything callable with text.
        data: one dataset (dict or list).
        datasets: several datasets as ``{"name": data}``.
        verbose: ``False``, ``True`` or ``2``.
        model: deployment / model name, needed only for a raw OpenAI client.
        config: limits; see :class:`JsonAgentConfig`.
        **options: anything else :class:`JsonAgent` accepts, for example
            ``limiter`` or ``dataset_name``.

    Example:
        >>> agent = create_json_agent(llm=llm, data=clients, verbose=True)   # doctest: +SKIP
        >>> agent.run("Which client has the highest equity value?")          # doctest: +SKIP
    """
    return JsonAgent(llm, data, datasets=datasets, verbose=verbose, model=model, config=config, **options)


def run_json_agent(llm: Any, data: Any, question: str, verbose: bool | int = False, **options: Any) -> JsonAgentResult:
    """Ask one question in one line.

    Example:
        >>> run_json_agent(llm, clients, "How many clients are there?")      # doctest: +SKIP
    """
    return create_json_agent(llm, data, verbose=verbose, **options).run(question)
