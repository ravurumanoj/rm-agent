"""Data layer of the JSON agent: values, paths, schema, datasets.

Part 1 of the agent core (``json_agent_data.py``, ``json_agent_tools.py``,
``json_agent_llm.py``, ``json_agent_core.py``, ``json_agent_prompts.py``).

This file holds everything that touches the *data* and knows nothing about
tools, prompts or LLMs, so every piece in here can be tested on its own.  The
tools in ``json_agent_tools.py`` are built on top of it.

What is inside, in order:

1.  ``JsonAgentConfig``      - every limit and setting, in one pydantic model.
2.  Error codes / ``ToolFailure`` / ``ToolResult`` - the one result shape
    every tool returns, and the structured errors it can carry.
3.  Token estimation        - ``tiktoken`` when installed, characters / 4 when not.
4.  Type conversion         - one place that turns any value into a number and
    compares two values safely.
5.  Safe expression evaluator - arithmetic parsed with ``ast``, never ``eval``.
6.  Paths                   - a path is a list of keys / indexes, ``"*"`` means
    "all", ``-1`` means "last".
7.  Schema extraction       - a readable summary of any JSON shape, built
    without recursion.
8.  Search index            - built once, reused by every ``search`` call.
9.  Value shaping           - trimming a value down to what the LLM asked for,
    and ``prepare_data``, which removes null / excluded fields before a run.
10. ``Dataset`` / ``DataStore`` - the data of one run, held in memory.

Only ``pydantic`` is required.  ``tiktoken`` and ``rapidfuzz`` are used when
they are installed and silently replaced by a built-in fallback when they are
not.
"""

from __future__ import annotations

import ast
import json
import math
import re
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "JsonAgentConfig",
    "ToolFailure",
    "ToolError",
    "ToolIssue",
    "ToolStats",
    "PageInfo",
    "ToolResult",
    "ERROR_CODES",
    "MISSING",
    "PathElement",
    "estimate_tokens",
    "compact_json",
    "tokenizer_name",
    "to_number",
    "number_out",
    "normalise_text",
    "compare_values",
    "COMPARISON_OPS",
    "SafeExpression",
    "resolve_path",
    "get_field",
    "field_label",
    "path_text",
    "did_you_mean",
    "build_schema",
    "render_schema",
    "schema_node_at",
    "SchemaNode",
    "SearchIndex",
    "shape_value",
    "plain_fields",
    "prepare_data",
    "make_dataset",
    "Dataset",
    "DataStore",
]

# A path element the LLM may send.  Anything else is refused by pydantic.
PathElement = str | int

MISSING = object()
"""Sentinel for "the field is not there at all", which is not the same as ``None``."""



# ---------------------------------------------------------------------------
# 1. Configuration: every limit and setting of a run
# ---------------------------------------------------------------------------


class JsonAgentConfig(BaseModel):
    """Every limit of the agent, the compaction and the service, in one place.

    The defaults are the ones agreed in the plan.  Pass your own when the model
    or the deployment is different, for example a smaller context window or
    another Azure quota.
    """

    model_config = ConfigDict(extra="forbid")

    # --- agent loop -------------------------------------------------------
    max_iterations: int = Field(15, ge=1, description="Maximum LLM turns in the loop.")
    max_parallel_tool_calls: int = Field(8, ge=1, description="Tool calls run at the same time from one reply.")
    max_tool_result_tokens: int = Field(6000, ge=200, description="Bigger tool results are paged, never cut silently.")
    timeout_seconds: float = Field(300.0, gt=0, description="Whole run, in seconds (5 minutes).")
    finish_reserve_seconds: float | None = Field(
        None,
        ge=0,
        description="Seconds at the end of the run kept for writing the final answer, which no other "
        "step may use, so a run cut short still ends with an answer. Default: 20% of timeout_seconds, "
        "at least 20 and at most 60; never more than half of it.",
    )
    answer_style: Literal["brief", "detailed"] = Field("detailed", description="Length of the final answer: a short summary or a fuller explanation.")
    max_listing_rows: int = Field(
        100,
        ge=1,
        le=1000,
        description="Most rows of a listing Python writes into an answer (final_answer.listing); "
        "with more, the answer says how many there are and how to narrow the request.",
    )
    max_output_tokens: int = Field(
        30_000,
        ge=256,
        description="Longest reply the model may write, for clients whose API needs a limit (Anthropic). "
        "A detailed answer that lists many records needs the room; the model stops when it is done, "
        "so a high limit costs nothing extra. OpenAI-compatible clients get no limit: the model's own applies.",
    )

    # --- context and compaction ------------------------------------------
    context_budget_tokens: int = Field(50_000, ge=1000, description="Our working context limit.")
    compaction_trigger_tokens: int = Field(40_000, ge=500, description="Map-reduce starts at this size.")
    compaction_target_tokens: int = Field(20_000, ge=100, description="Size we try to shrink down to.")
    map_chunk_tokens: int = Field(8_000, ge=100, description="Size of one map chunk during compaction.")

    # --- errors and repeated calls ---------------------------------------
    max_same_error: int = Field(2, ge=1, description="How often the same failing call is allowed.")
    max_tool_errors_total: int = Field(6, ge=1, description="Total tool errors before the answer is forced.")
    max_duplicate_calls: int = Field(3, ge=1, description="Identical successful calls served from cache before the answer is forced.")
    llm_retries: int = Field(2, ge=0, description="Retries for temporary LLM errors only.")

    # --- several agents working on one question --------------------------
    max_delegation_rounds: int = Field(2, ge=1, description="How often consolidate may go back to delegate.")
    max_datasets: int = Field(50, ge=1, description="Datasets per request, so a huge batch fails clearly, not slowly.")

    # --- rate limits ------------------------------------------------------
    # The defaults are about 90% of one Azure gpt-5.4-mini deployment quota
    # (197 requests and 197,000 tokens per minute).  Set them from the quota
    # of whichever deployment you use; the token limit is hit first.
    max_concurrent_llm_calls: int = Field(10, ge=1, description="LLM calls at the same time.")
    requests_per_minute: int = Field(180, ge=1, description="90% of the deployment's 197 requests/min.")
    tokens_per_minute: int = Field(180_000, ge=1000, description="90% of the deployment's 197,000 tokens/min.")

    # --- schema and search sizes -----------------------------------------
    schema_token_budget: int = Field(3000, ge=200, description="Size of the schema summary in the system prompt.")
    schema_sample_size: int = Field(500, ge=10, description="Items of a big list / collection looked at while building the schema.")
    schema_max_keys: int = Field(50, ge=5, description="Keys shown for one large object; the rest are counted, not listed.")
    search_record_tokens: int = Field(600, ge=100, description="Size cap for one record returned by search.")
    search_index_limit: int = Field(400_000, ge=1000, description="Entries kept in the search index of one dataset.")

    # --- what the agent sees of nested data -------------------------------
    # The LLM never gets a dataset whole: it reads the schema, then asks for
    # the parts it needs at the depth it needs.  These decide how much one
    # tool result shows, and what is removed before the run starts.
    schema_max_depth: int = Field(6, ge=1, le=12, description="Levels of nesting shown in the schema summary of the system prompt.")
    max_text_chars: int = Field(400, ge=50, description="Longest text shown whole in a tool result; longer text is cut with a visible '(+N chars)' marker and can be read whole with get_values max_chars.")
    drop_null_fields: bool = Field(False, description="Remove object keys whose value is null (or NaN) before the run. List items are never removed.")
    exclude_fields: list[str] = Field(
        default_factory=list,
        description="Keys removed before the run: a plain name is removed at any depth, a dotted path from the "
        "dataset root (* for any key or index) only there, e.g. ['_links', 'meta', 'data.*.audit'].",
    )

    # --- service: loading files -------------------------------------------
    max_file_mb: float = Field(200.0, gt=0, description="A bigger file is refused before it is read.")

    # --- optional pricing, only used to fill result.usage.cost -----------
    price_per_1k_prompt_tokens: float | None = None
    price_per_1k_completion_tokens: float | None = None

    # --- debugging --------------------------------------------------------
    return_messages: bool = Field(False, description="Also return the whole message history on the result.")


# ---------------------------------------------------------------------------
# 2. Errors and the one tool result shape
# ---------------------------------------------------------------------------

# Every error the LLM can see has one of these codes.  Keeping the list short
# and fixed means the prompt can explain them and the loop can count them.
ERROR_CODES = (
    "dataset_not_found",
    "path_not_found",
    "key_not_found",
    "index_out_of_range",
    "not_a_collection",
    "not_an_object",
    "wildcard_no_match",
    "field_missing",
    "type_mismatch",
    "not_numeric",
    "no_valid_values",
    "division_by_zero",
    "invalid_expression",
    "invalid_argument",
    "unknown_tool",
    "join_no_matches",
    "result_paged",
    "internal_error",
)


class ToolFailure(Exception):
    """A tool could not do its job, with a reason the LLM can act on.

    This is never a crash: the loop catches it and sends it back to the LLM as
    a normal tool result with ``ok: false``, so a bad argument or a missing
    path costs one turn instead of ending the run.

    Args:
        code: one of ``ERROR_CODES``.
        message: what went wrong, in plain words.
        hint: what to do instead, for example the keys that do exist.
        details: anything extra that is useful for debugging.
    """

    def __init__(self, code: str, message: str, hint: str | None = None, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details or {}

    def as_error(self) -> "ToolError":
        """The exception as the ``error`` block of a tool result."""
        return ToolError(code=self.code, message=self.message, hint=self.hint, details=self.details or None)


class ToolError(BaseModel):
    """The ``error`` part of a failed tool result."""

    code: str
    message: str
    hint: str | None = None
    details: dict | None = None


class ToolIssue(BaseModel):
    """One group of values that were skipped or converted.

    At most 5 examples are kept, so one bad column never floods the context.
    """

    code: str
    field: str | None = None
    count: int = 0
    examples: list[dict] = Field(default_factory=list)

    def add_example(self, example: dict) -> None:
        """Count one more value of this kind and keep the first 5 as examples."""
        self.count += 1
        if len(self.examples) < 5:
            self.examples.append(example)


class ToolStats(BaseModel):
    """Row and value counts reported by ``query_records``, ``aggregate`` and
    ``join_records``, so the LLM can see how much of the data it really used."""

    rows_total: int | None = None
    rows_matched: int | None = None
    values_used: int | None = None
    values_missing: int | None = None
    values_invalid: int | None = None


class PageInfo(BaseModel):
    """Paging information; ``next_offset`` is ``None`` on the last page."""

    total: int
    offset: int
    limit: int
    next_offset: int | None = None


class ToolResult(BaseModel):
    """The single shape that every tool returns.

    The LLM always knows where to look, and the loop can treat all tools the
    same way.  Fields that do not apply are dropped before the result is sent,
    so nothing wastes tokens.
    """

    ok: bool
    tool: str
    result_id: str | None = None
    data: Any = None
    stats: ToolStats | None = None
    issues: list[ToolIssue] | None = None
    page: PageInfo | None = None
    notes: list[str] | None = None
    error: ToolError | None = None

    def for_llm(self) -> dict:
        """The result as a small dict, with empty and unused fields dropped."""
        out = self.model_dump(exclude_none=True)
        if not out.get("issues"):
            out.pop("issues", None)
        if not out.get("notes"):
            out.pop("notes", None)
        if self.stats is not None:
            stats = self.stats.model_dump(exclude_none=True)
            if stats:
                out["stats"] = stats
            else:
                out.pop("stats", None)
        return out


# ---------------------------------------------------------------------------
# 3. Token estimation and compact JSON
# ---------------------------------------------------------------------------

_ENCODER: Any = None
_ENCODER_TRIED = False


def _get_encoder() -> Any:
    """Load the tiktoken encoder once; return ``None`` when it is unavailable."""
    global _ENCODER, _ENCODER_TRIED
    if not _ENCODER_TRIED:
        _ENCODER_TRIED = True
        try:  # pragma: no cover - depends on the machine
            import tiktoken

            _ENCODER = tiktoken.get_encoding("cl100k_base")
        except Exception:
            _ENCODER = None
    return _ENCODER


def _json_default(value: Any) -> Any:
    """Make the few non-JSON types we can meet printable."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, set):
        return sorted(value, key=str)
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_none=True)
    return str(value)


def compact_json(value: Any) -> str:
    """Dump ``value`` as JSON with no spare spaces (what we send to the LLM)."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=_json_default)


# Above this many characters a text is counted as characters / 4.  Every
# budget the agent keeps (one tool result, the context) is far below it and
# stays exact; only the size of a whole dataset is estimated, where
# tokenising tens of megabytes cost seconds on every question.
_EXACT_TOKENS_UP_TO = 400_000


def estimate_tokens(value: Any) -> int:
    """Estimate how many tokens ``value`` costs.

    Uses ``tiktoken`` (``cl100k_base``) when installed, otherwise characters / 4,
    as it also does for very long text.  Estimates drive our own budgets
    only; the token numbers in the result come from the provider.
    """
    text = value if isinstance(value, str) else compact_json(value)
    encoder = _get_encoder()
    if encoder is None or len(text) > _EXACT_TOKENS_UP_TO:
        return max(1, len(text) // 4)
    try:
        return len(encoder.encode(text, disallowed_special=()))
    except Exception:  # pragma: no cover - defensive
        return max(1, len(text) // 4)


def tokenizer_name() -> str:
    """Which counter is in use, so the result can say how it was measured."""
    return "tiktoken/cl100k_base" if _get_encoder() is not None else "chars/4"


# ---------------------------------------------------------------------------
# 4. Type conversion: numbers, dates and comparisons
# ---------------------------------------------------------------------------

# Text that means "there is no value here".  Counted as missing, not invalid.
MISSING_TOKENS = {
    "", "-", "--", "---", "n/a", "n.a.", "na", "none", "null", "nil", "nan",
    "not available", "not applicable", "unknown", "?", "#n/a", "#na",
}
CURRENCY_CHARS = "₹$€£¥₩₽¢₪₺"
# The currency each symbol stands for, so "₹500" and "INR 500" count as one
# currency and "$5" next to "₹5" is seen as a mix.
_SYMBOL_CURRENCY = {
    "₹": "INR", "$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY",
    "₩": "KRW", "₽": "RUB", "¢": "¢", "₪": "ILS", "₺": "TRY",
}
# Currency codes written next to an amount: "INR 1,00,000", "500 USD",
# "Rs. 5,000".  A space (or the dot of "Rs.") has to separate code and number,
# so an id such as "EUR123" stays an id.
_CURRENCY_CODES = (
    "INR|USD|EUR|GBP|JPY|CNY|SGD|AED|CHF|AUD|CAD|HKD|SAR|QAR|KWD|BHD|OMR|ZAR|"
    "NZD|SEK|NOK|DKK|MYR|THB|IDR|KRW|BRL|MXN|RUB|TRY|RS"
)
_CODE_BEFORE_RE = re.compile(rf"(?:({_CURRENCY_CODES})\s+|(RS\.)\s*)(.+)", re.IGNORECASE)
_CODE_AFTER_RE = re.compile(rf"(.+?)\s+({_CURRENCY_CODES})\.?", re.IGNORECASE)
TRUE_WORDS = {"true", "yes", "y", "t", "1"}
FALSE_WORDS = {"false", "no", "n", "f", "0"}
_THOUSANDS_RE = re.compile(r"[+-]?\d{1,3}(,\d{3})+(\.\d+)?")
# Indian grouping: 1,00,000 (one lakh) and 12,34,567 - pairs before the last three.
_INDIAN_THOUSANDS_RE = re.compile(r"[+-]?\d{1,2}(,\d{2})+,\d{3}(\.\d+)?")
_SPACED_THOUSANDS_RE = re.compile(r"[+-]?\d{1,3}( \d{3})+(\.\d+)?")
_ISO_DATE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?\s?(Z|z|[+-]\d{2}:?\d{2})?)?"
)


@dataclass
class NumberConversion:
    """What came out of :func:`to_number`.

    Attributes:
        status: ``ok``, ``missing`` (no value at all) or ``invalid`` (there is a
            value, but it is not a number).
        value: the number as ``Decimal`` when ``status`` is ``ok``.
        integral: ``True`` when the value is a whole number.  A sum of whole
            numbers stays whole; averages and divisions become decimals.
        note: short remark when the text had to be cleaned, for example a
            currency symbol that was removed.
        reason: why it is missing or invalid, in words the LLM can pass on.
        currency: the currency a symbol or code in the text named (``INR``,
            ``USD``, ...), so a total over mixed currencies can be caught.
    """

    status: Literal["ok", "missing", "invalid"]
    value: Decimal | None = None
    integral: bool = False
    note: str | None = None
    reason: str | None = None
    currency: str | None = None


def normalise_text(value: Any) -> str:
    """Lower-case, trim, Unicode-normalise and collapse repeated spaces."""
    text = value if isinstance(value, str) else str(value)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.casefold()


def split_key_words(key: Any) -> str:
    """Turn a key name into words: ``targetAllocation`` -> ``target allocation``.

    Used by ``search`` so that a word the user typed can match a
    camel-case or snake-case key name.
    """
    text = re.sub(r"[_\-./]+", " ", str(key))
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    text = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def to_number(value: Any) -> NumberConversion:
    """Turn any value into a number.

    Every tool that does arithmetic goes through this one function, so a value
    is read the same way everywhere.  The outcome is one of three statuses,
    and ``missing`` is always counted apart from ``invalid`` so a result can
    say "3 rows had no value" rather than "3 rows were bad".

    The rules, in short:

    ===========================  ====================================
    Value                        Result
    ===========================  ====================================
    ``int`` / ``float``          used as is; ``NaN`` missing, ``inf`` invalid
    ``"42"``, ``" -3.5 "``       number
    ``"1,234.56"``               1234.56, with a note
    ``"12,34,567"`` (Indian)     1234567, with a note
    ``"$5"``, a currency symbol  5, with a note and ``currency``
    ``"INR 1,00,000"``, ``"Rs. 500"``  the number, with a note and ``currency``
    ``"5,000/-"``                5000
    ``"12%"``                    12, **not** 0.12, with a note
    ``"(500)"``                  -500 (accounting negative)
    ``"1.234,56"``               invalid: ambiguous decimal separator
    ``True`` / ``False``         invalid: a bool is not a number
    ``""``, ``"N/A"``, ``None``  missing
    ``"abc"``, object, list      invalid, with the reason
    ===========================  ====================================

    A percentage is deliberately kept as the number that was written.
    Dividing it by 100 would silently change a figure the user can see in
    their own file.

    Returns:
        A :class:`NumberConversion` carrying the status, the ``Decimal``
        value when it converted, and a note or reason to pass on to the LLM.
    """
    if value is None:
        return NumberConversion("missing", reason="no value (null)")
    if isinstance(value, bool):
        return NumberConversion("invalid", reason="boolean is not a number; compare it with == true instead")
    if isinstance(value, int):
        return NumberConversion("ok", Decimal(value), integral=True)
    if isinstance(value, float):
        if math.isnan(value):
            # pandas, and many APIs built on it, write "no value" as NaN.
            return NumberConversion("missing", reason="missing value (NaN)")
        if not math.isfinite(value):
            return NumberConversion("invalid", reason="not a finite number")
        return NumberConversion("ok", Decimal(str(value)), integral=float(value).is_integer())
    if isinstance(value, Decimal):
        if value.is_nan():
            return NumberConversion("missing", reason="missing value (NaN)")
        if not value.is_finite():
            return NumberConversion("invalid", reason="not a finite number")
        return NumberConversion("ok", value, integral=value == value.to_integral_value())
    if isinstance(value, (dict, list, tuple, set)):
        kind = "object" if isinstance(value, dict) else "list"
        return NumberConversion("invalid", reason=f"value is a {kind}, not a number; use a deeper path")
    if isinstance(value, (datetime, date)):
        return NumberConversion("invalid", reason="value is a date, not a number")
    if not isinstance(value, str):
        return NumberConversion("invalid", reason=f"cannot convert {type(value).__name__} to a number")

    raw = value.strip()
    if normalise_text(raw) in MISSING_TOKENS:
        return NumberConversion("missing", reason=f"missing value ({raw!r})")

    notes: list[str] = []
    currency: str | None = None
    text, negative = _accounting_negative(raw)

    # A sign written before the currency, as an amount usually is: "-USD 7,421,295.56", "-$28,199,059.44".  It is
    # taken off here so the currency reads exactly as it would without one, and put back on the number below.
    if text[:1] in ("-", "+"):
        negative = negative or text[0] == "-"
        text = text[1:].lstrip()

    code = _CODE_BEFORE_RE.fullmatch(text)
    if code:
        currency, text = (code.group(1) or code.group(2)), code.group(3)
    else:
        code = _CODE_AFTER_RE.fullmatch(text)
        if code:
            currency, text = code.group(2), code.group(1)
    if code:
        currency = currency.upper().rstrip(".")
        currency = "INR" if currency == "RS" else currency
        notes.append("currency code removed")
        text = text.strip()
        if not negative:
            text, negative = _accounting_negative(text)
    if negative:
        notes.insert(0, "accounting negative")

    if text.endswith("/-"):  # "5,000/-", the Indian way of closing an amount
        text = text[:-2].strip()

    percent = text.endswith("%")
    if percent:
        text = text[:-1].strip()

    symbols = [ch for ch in text if ch in CURRENCY_CHARS]
    if symbols:
        text = "".join(ch for ch in text if ch not in CURRENCY_CHARS).strip()
        notes.append("currency symbol removed")
        currency = currency or _SYMBOL_CURRENCY.get(symbols[0], symbols[0])

    if " " in text and _SPACED_THOUSANDS_RE.fullmatch(text):
        text = text.replace(" ", "")
        notes.append("thousand separators removed")

    if "," in text:
        # Only real digit grouping is accepted - the 1,234,567 kind or the
        # Indian 12,34,567 kind - so "1,5" or "1,2,3.5" is never guessed at.
        if "." in text and text.rindex(",") > text.rindex("."):
            return NumberConversion("invalid", reason=f"ambiguous number format (comma as decimal?) in {raw!r}")
        if not (_THOUSANDS_RE.fullmatch(text) or _INDIAN_THOUSANDS_RE.fullmatch(text)):
            return NumberConversion("invalid", reason=f"ambiguous number format (comma as decimal?) in {raw!r}")
        text = text.replace(",", "")
        notes.append("thousand separators removed")

    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return NumberConversion("invalid", reason=f"cannot convert {raw!r} (text) to a number")
    if not number.is_finite():
        return NumberConversion("invalid", reason=f"{raw!r} is not a finite number")

    if negative:
        number = -number
    if percent:
        notes.append("percent sign removed; kept as written (12% -> 12, not 0.12)")

    return NumberConversion(
        "ok",
        number,
        integral=number == number.to_integral_value(),
        note="; ".join(notes) if notes else None,
        currency=currency,
    )


def _accounting_negative(text: str) -> tuple[str, bool]:
    """``(500)`` is how accounts write -500: return the inside and the sign."""
    text = text.strip()
    if text.startswith("(") and text.endswith(")"):
        return text[1:-1].strip(), True
    return text, False


def number_out(value: Decimal, prefer_int: bool = False) -> int | float:
    """Turn a ``Decimal`` back into a plain number with float noise removed.

    Sums and averages are computed as ``Decimal`` so that ``0.1 + 0.2`` is
    ``0.3`` and not ``0.30000000000000004``.  This turns the result back
    into a plain ``int`` or ``float`` for the LLM.
    """
    if prefer_int and value == value.to_integral_value():
        return int(value)
    try:
        exponent = value.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -10:
            value = value.quantize(Decimal("1E-10"))
    except (InvalidOperation, ValueError):  # pragma: no cover - very large numbers
        pass
    number = float(value)
    if prefer_int and number.is_integer():
        return int(number)
    return number


def parse_date(value: Any) -> datetime | None:
    """Parse clear ISO dates only.

    ``2026-10-29`` and ``2026-10-29T10:00:00Z`` are read as dates.  An
    ambiguous format such as ``03/04/2026`` is left alone and compared as
    text, because guessing day-first or month-first would silently change
    the answer.
    """
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo is not None else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not _ISO_DATE_RE.fullmatch(text):
        return None
    cleaned = text.replace(" ", "T", 1) if " " in text else text
    cleaned = re.sub(r"[Zz]$", "+00:00", cleaned)
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed


def _to_bool(value: Any) -> bool | None:
    """Read ``true`` / ``false`` / ``yes`` / ``no`` / ``1`` / ``0``; ``None`` when unclear."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = normalise_text(value)
        if text in TRUE_WORDS:
            return True
        if text in FALSE_WORDS:
            return False
    return None


COMPARISON_OPS = (
    "==", "!=", ">", ">=", "<", "<=", "in", "not_in", "contains", "not_contains",
    "starts_with", "ends_with", "between", "exists", "not_exists", "is_null", "not_null",
    # "the last N days": turned into two plain date conditions by the tools
    # before any row is compared (see resolve_relative_dates), never row by row.
    "last_days",
)


@dataclass
class CompareOutcome:
    """Result of one comparison.

    ``status`` is ``ok`` when the two values could be compared, ``missing`` when
    the field had no value, and ``type_mismatch`` when the types do not allow
    the operator (for example ``"abc" > 5``).  Rows that are not ``ok`` never
    match and are counted separately, so the result can say how many rows
    were skipped and why.
    """

    matched: bool
    status: Literal["ok", "missing", "type_mismatch"] = "ok"
    note: str | None = None


def _apply_order(left: Any, op: str, right: Any) -> bool:
    """Run the operator on two values that are already of the same kind."""
    if op == "==":
        return left == right
    if op == "!=":
        return left != right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    if op == "<":
        return left < right
    return left <= right


def _contains(left: Any, right: Any, case_sensitive: bool) -> tuple[bool, str | None]:
    """``contains`` works on text (substring), lists (membership) and objects (key)."""
    if isinstance(left, str):
        hay = left if case_sensitive else normalise_text(left)
        needle = str(right) if case_sensitive else normalise_text(right)
        return needle in hay, None
    if isinstance(left, list):
        hit = any(compare_values(item, "==", right, case_sensitive).matched for item in left)
        return hit, "checked list membership"
    if isinstance(left, dict):
        keys = set(left.keys()) if case_sensitive else {normalise_text(k) for k in left}
        needle = right if case_sensitive else normalise_text(right)
        return needle in keys, "checked object keys"
    return False, "value is not text, a list or an object"


def _is_null(value: Any) -> bool:
    """``None``, or a float NaN - the way pandas writes "no value"."""
    return value is None or (isinstance(value, float) and math.isnan(value))


def compare_values(left: Any, op: str, right: Any = None, case_sensitive: bool = False) -> CompareOutcome:
    if op == "last_days":
        # Needs every row to know where the data ends, so it is resolved once
        # per call; reaching here would mean a tool forgot to do that.
        raise ToolFailure("invalid_argument", "'last_days' must be resolved before rows are compared")
    return _compare_values(left, op, right, case_sensitive)


def _compare_values(left: Any, op: str, right: Any = None, case_sensitive: bool = False) -> CompareOutcome:
    """Compare two values safely.

    Numbers are compared as numbers (text such as ``"5"`` is converted first),
    clear ISO dates as dates, and everything else as trimmed, case-insensitive
    text.  A comparison that makes no sense never raises; it comes back as
    ``type_mismatch`` so the tool can report it.

    Args:
        left: the value from the data, or ``MISSING`` when the field is absent.
        op: one of :data:`COMPARISON_OPS`.
        right: the value from the condition.
        case_sensitive: compare text exactly (default is case-insensitive).
    """
    if op not in COMPARISON_OPS:
        raise ToolFailure(
            "invalid_argument",
            f"unknown operator {op!r}",
            hint="use one of: " + ", ".join(COMPARISON_OPS),
        )

    present = left is not MISSING
    if op == "exists":
        return CompareOutcome(present)
    if op == "not_exists":
        return CompareOutcome(not present)
    if op == "is_null":
        return CompareOutcome(not present or _is_null(left))
    if op == "not_null":
        return CompareOutcome(present and not _is_null(left))

    if not present:
        return CompareOutcome(False, "missing", "field not present")

    if op in ("in", "not_in"):
        values = right if isinstance(right, (list, tuple, set)) else [right]
        hit = any(compare_values(left, "==", item, case_sensitive).matched for item in values)
        return CompareOutcome(hit if op == "in" else not hit)

    if op in ("contains", "not_contains"):
        hit, note = _contains(left, right, case_sensitive)
        return CompareOutcome(hit if op == "contains" else not hit, note=note)

    if op in ("starts_with", "ends_with"):
        if not isinstance(left, str):
            return CompareOutcome(False, "type_mismatch", f"{op} needs text, got {type(left).__name__}")
        hay = left if case_sensitive else normalise_text(left)
        needle = str(right) if case_sensitive else normalise_text(right)
        return CompareOutcome(hay.startswith(needle) if op == "starts_with" else hay.endswith(needle))

    if op == "between":
        if not isinstance(right, (list, tuple)) or len(right) != 2:
            raise ToolFailure("invalid_argument", "'between' needs a value of exactly two items [low, high]")
        low = compare_values(left, ">=", right[0], case_sensitive)
        if low.status != "ok":
            return low
        high = compare_values(left, "<=", right[1], case_sensitive)
        if high.status != "ok":
            return high
        return CompareOutcome(low.matched and high.matched)

    if _is_null(left) or right is None:
        if op in ("==", "!="):
            same = _is_null(left) and right is None
            return CompareOutcome(same if op == "==" else not same)
        return CompareOutcome(False, "missing", "null value cannot be ordered")

    # Booleans support equality only, with a fixed yes / no / 1 / 0 mapping.
    if isinstance(left, bool) or isinstance(right, bool):
        left_bool, right_bool = _to_bool(left), _to_bool(right)
        if left_bool is None or right_bool is None:
            return CompareOutcome(False, "type_mismatch", "cannot read the other side as true/false")
        if op in ("==", "!="):
            same = left_bool == right_bool
            return CompareOutcome(same if op == "==" else not same)
        return CompareOutcome(False, "type_mismatch", "booleans support only == and !=")

    left_number, right_number = to_number(left), to_number(right)
    if left_number.status == "ok" and right_number.status == "ok":
        note = "text compared as a number" if isinstance(left, str) or isinstance(right, str) else None
        return CompareOutcome(_apply_order(left_number.value, op, right_number.value), note=note)

    left_date, right_date = parse_date(left), parse_date(right)
    if left_date is not None and right_date is not None:
        return CompareOutcome(_apply_order(left_date, op, right_date), note="compared as dates")

    if isinstance(left, str) and isinstance(right, str):
        a = left.strip() if case_sensitive else normalise_text(left)
        b = right.strip() if case_sensitive else normalise_text(right)
        note = None if op in ("==", "!=") else "text compared alphabetically"
        return CompareOutcome(_apply_order(a, op, b), note=note)

    if isinstance(left, (dict, list)):
        if op in ("==", "!="):
            same = left == right
            return CompareOutcome(same if op == "==" else not same)
        return CompareOutcome(False, "type_mismatch", "value is an object or list; use a deeper field")

    if op in ("==", "!="):
        same = normalise_text(left) == normalise_text(right)
        return CompareOutcome(same if op == "==" else not same)

    reason = left_number.reason or right_number.reason or "types cannot be ordered"
    return CompareOutcome(False, "type_mismatch", reason)


# ---------------------------------------------------------------------------
# 5. Safe expression evaluator
# ---------------------------------------------------------------------------

_MAX_EXPONENT = 64
_ALLOWED_FUNCTIONS = ("abs", "round", "min", "max", "sum", "avg", "sqrt")


def _dotted_name(node: ast.AST) -> str | None:
    """``a.b.c`` as one name, or ``None`` when it is not a plain dotted name."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


class SafeExpression:
    """Arithmetic the LLM wrote, parsed with ``ast`` and run on ``Decimal``.

    Only numbers, names, ``+ - * / // % **``, brackets, unary minus and the
    functions ``abs round min max sum avg sqrt`` are accepted.  There is no
    ``eval``, no attribute access and no indexing, so an expression can never
    reach anything outside the values it is given.

    A field name with spaces or symbols is written as ``field("Total Amount")``.

    Example:
        >>> SafeExpression("units * current_price").evaluate(
        ...     {"units": Decimal(200), "current_price": Decimal(1680)}
        ... )
        Decimal('336000')
    """

    def __init__(self, expression: str):
        if not isinstance(expression, str) or not expression.strip():
            raise ToolFailure("invalid_expression", "the expression is empty")
        self.source = expression.strip()
        try:
            tree = ast.parse(self.source, mode="eval")
        except SyntaxError as exc:
            raise ToolFailure(
                "invalid_expression",
                f"cannot read the expression {self.source!r}: {exc.msg}",
                hint="use plain arithmetic over field names, e.g. (a - b) / b * 100",
            ) from exc
        self.names: list[str] = []
        self._check(tree.body)
        self._tree = tree.body

    # -- validation --------------------------------------------------------
    def _check(self, node: ast.AST) -> None:
        """Walk the parsed expression once and refuse anything not allowed."""
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ToolFailure("invalid_expression", f"only numbers are allowed, found {node.value!r}")
            return
        if isinstance(node, ast.Name):
            if node.id not in self.names:
                self.names.append(node.id)
            return
        if isinstance(node, ast.Attribute):
            # A field inside a record is written in dot form, e.g.
            # quote.price. Python reads that as an attribute, so we turn it
            # back into one dotted field name.
            dotted = _dotted_name(node)
            if dotted is None:
                raise ToolFailure(
                    "invalid_expression",
                    "only plain field names and dotted field names are allowed",
                )
            if dotted not in self.names:
                self.names.append(dotted)
            return
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
                raise ToolFailure("invalid_expression", f"operator {type(node.op).__name__} is not allowed")
            self._check(node.left)
            self._check(node.right)
            return
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub)):
                raise ToolFailure("invalid_expression", "only unary + and - are allowed")
            self._check(node.operand)
            return
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ToolFailure("invalid_expression", "only plain function names are allowed")
            name = node.func.id
            if node.keywords:
                raise ToolFailure("invalid_expression", "functions take positional arguments only")
            if name == "field":
                if len(node.args) != 1 or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
                    raise ToolFailure(
                        "invalid_expression",
                        'field() takes one text argument, e.g. field("Total Amount")',
                    )
                field_name = node.args[0].value
                if field_name not in self.names:
                    self.names.append(field_name)
                return
            if name not in _ALLOWED_FUNCTIONS:
                raise ToolFailure(
                    "invalid_expression",
                    f"function {name!r} is not allowed",
                    hint="allowed functions: " + ", ".join(_ALLOWED_FUNCTIONS) + ' and field("name with spaces")',
                )
            for argument in node.args:
                self._check(argument)
            return
        if isinstance(node, (ast.List, ast.Tuple)):
            for item in node.elts:
                self._check(item)
            return
        raise ToolFailure(
            "invalid_expression",
            f"{type(node).__name__} is not allowed in an expression",
            hint="use only numbers, field names, + - * / // % ** and the allowed functions",
        )

    # -- evaluation --------------------------------------------------------
    def evaluate(self, variables: Mapping[str, Any]) -> Decimal:
        """Run the expression with ``variables`` (already converted to numbers).

        Raises:
            ToolFailure: division by zero, an unknown name, an exponent that is
                too large, or a result that is not a finite number.  These are
                reported per row and never crash the call.
        """
        value = self._eval(self._tree, variables)
        if not isinstance(value, Decimal):
            value = Decimal(str(value))
        if not value.is_finite():
            raise ToolFailure("invalid_expression", f"the expression gave a value that is not finite: {value}")
        return value

    def _eval(self, node: ast.AST, variables: Mapping[str, Any]) -> Decimal:
        if isinstance(node, ast.Constant):
            return Decimal(str(node.value))
        if isinstance(node, ast.Name):
            return self._lookup(node.id, variables)
        if isinstance(node, ast.Attribute):
            return self._lookup(_dotted_name(node) or "", variables)
        if isinstance(node, ast.UnaryOp):
            value = self._eval(node.operand, variables)
            return -value if isinstance(node.op, ast.USub) else value
        if isinstance(node, ast.BinOp):
            left = self._eval(node.left, variables)
            right = self._eval(node.right, variables)
            return self._binary(node.op, left, right)
        if isinstance(node, ast.Call):
            return self._call(node, variables)
        if isinstance(node, (ast.List, ast.Tuple)):  # pragma: no cover - only inside sum()/min()
            raise ToolFailure("invalid_expression", "a list is only allowed inside sum(), min() or max()")
        raise ToolFailure("invalid_expression", f"{type(node).__name__} is not allowed")

    def _lookup(self, name: str, variables: Mapping[str, Any]) -> Decimal:
        if name not in variables:
            known = ", ".join(sorted(str(key) for key in variables)[:20]) or "none"
            raise ToolFailure(
                "invalid_expression",
                f"{name!r} is not one of the values given to the expression",
                hint=f"values available: {known}",
            )
        value = variables[name]
        if isinstance(value, Decimal):
            return value
        converted = to_number(value)
        if converted.status != "ok":
            raise ToolFailure("not_numeric", f"{name!r}: {converted.reason}")
        return converted.value

    def _binary(self, op: ast.operator, left: Decimal, right: Decimal) -> Decimal:
        if isinstance(op, ast.Add):
            return left + right
        if isinstance(op, ast.Sub):
            return left - right
        if isinstance(op, ast.Mult):
            return left * right
        if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)):
            if right == 0:
                raise ToolFailure("division_by_zero", "division by zero")
            if isinstance(op, ast.Div):
                return left / right
            if isinstance(op, ast.FloorDiv):
                return (left // right).to_integral_value()
            return left % right
        # Power: keep the exponent small so one expression cannot hang the run.
        if abs(right) > _MAX_EXPONENT:
            raise ToolFailure("invalid_expression", f"exponent {right} is too large (limit {_MAX_EXPONENT})")
        try:
            power = float(left) ** float(right)
        except (OverflowError, ValueError, ZeroDivisionError) as exc:
            raise ToolFailure("invalid_expression", f"cannot compute the power: {exc}") from exc
        if isinstance(power, complex):
            raise ToolFailure("invalid_expression", "a negative number to a fractional power has no real value")
        return Decimal(str(power))

    def _call(self, node: ast.Call, variables: Mapping[str, Any]) -> Decimal:
        name = node.func.id  # type: ignore[union-attr]
        if name == "field":
            return self._lookup(node.args[0].value, variables)  # type: ignore[attr-defined]

        values: list[Decimal] = []
        for argument in node.args:
            if isinstance(argument, (ast.List, ast.Tuple)):
                values.extend(self._eval(item, variables) for item in argument.elts)
            else:
                values.append(self._eval(argument, variables))

        if name == "abs":
            return abs(values[0])
        if name == "round":
            digits = int(values[1]) if len(values) > 1 else 0
            # Half up, as Excel and financial statements round: 2.5 -> 3,
            # 12.345 -> 12.35.  Python's own round() would give 2 and 12.34.
            try:
                return values[0].quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
            except InvalidOperation as exc:
                raise ToolFailure("invalid_expression", f"cannot round {values[0]} to {digits} places") from exc
        if name == "sqrt":
            if values[0] < 0:
                raise ToolFailure("invalid_expression", "sqrt of a negative number")
            return values[0].sqrt()
        if not values:
            raise ToolFailure("invalid_expression", f"{name}() needs at least one value")
        if name == "min":
            return min(values)
        if name == "max":
            return max(values)
        if name == "sum":
            return sum(values, Decimal(0))
        if name == "avg":
            return sum(values, Decimal(0)) / Decimal(len(values))
        raise ToolFailure("invalid_expression", f"function {name!r} is not allowed")  # pragma: no cover


# ---------------------------------------------------------------------------
# 6. Paths
# ---------------------------------------------------------------------------


def path_text(path: Sequence[Any]) -> str:
    """A path as short readable text, used in messages: ``C1001.holdings[0]``."""
    parts: list[str] = []
    for element in path:
        if isinstance(element, int):
            parts.append(f"[{element}]")
        elif parts:
            parts.append(f".{element}")
        else:
            parts.append(str(element))
    return "".join(parts) or "(root)"


def did_you_mean(wanted: Any, candidates: Sequence[Any], limit: int = 3) -> list[str]:
    """Closest key names to ``wanted``, for the hint of a ``key_not_found`` error."""
    wanted_text = normalise_text(wanted)
    if not wanted_text or not candidates:
        return []
    pool = [str(candidate) for candidate in candidates]
    try:  # rapidfuzz is much faster, but difflib gives the same idea
        from rapidfuzz import process, fuzz

        matches = process.extract(wanted_text, pool, scorer=fuzz.WRatio, limit=limit, score_cutoff=60)
        return [match[0] for match in matches]
    except Exception:
        import difflib

        return difflib.get_close_matches(str(wanted), pool, n=limit, cutoff=0.6)


def _step_into(value: Any, element: Any, so_far: list[Any]) -> Any:
    """Follow one path element, raising a clear ``ToolFailure`` when it does not fit."""
    if isinstance(value, dict):
        if element in value:
            return value[element]
        # The LLM sometimes sends a number for a key that is text, or the reverse.
        for key in value:
            if str(key) == str(element):
                return value[key]
        keys = list(value.keys())
        raise ToolFailure(
            "key_not_found",
            f"key {element!r} is not in {path_text(so_far)}",
            hint=_keys_hint(element, keys),
            details={"path": list(so_far), "available_keys": [str(key) for key in keys[:30]], "total_keys": len(keys)},
        )
    if isinstance(value, list):
        if isinstance(element, str):
            try:
                element = int(element)
            except ValueError:
                raise ToolFailure(
                    "type_mismatch",
                    f"{path_text(so_far)} is a list, so the next path element must be a number, not {element!r}",
                    hint=f"use an index between 0 and {len(value) - 1}, or \"*\" for every item",
                ) from None
        index = element + len(value) if element < 0 else element
        if 0 <= index < len(value):
            return value[index]
        raise ToolFailure(
            "index_out_of_range",
            f"index {element} is outside {path_text(so_far)} (it has {len(value)} items)",
            hint=f"use an index between 0 and {len(value) - 1}, -1 for the last item, or \"*\" for all",
            details={"length": len(value)},
        )
    raise ToolFailure(
        "not_a_collection",
        f"{path_text(so_far)} holds a {type(value).__name__}, so {element!r} cannot be looked up inside it",
        hint="use get_schema on the parent path to see the real shape",
    )


def _keys_hint(wanted: Any, keys: Sequence[Any]) -> str:
    """Hint text listing the keys that do exist, plus a "did you mean"."""
    suggestions = did_you_mean(wanted, keys)
    shown = ", ".join(str(key) for key in keys[:30])
    hint = f"keys here: {shown}" if shown else "this object has no keys"
    if len(keys) > 30:
        hint += f" (+{len(keys) - 30} more)"
    if suggestions:
        hint += " | did you mean: " + ", ".join(suggestions)
    return hint


def resolve_path(
    data: Any,
    path: Sequence[Any],
    missing: list[dict] | None = None,
    notes: list[str] | None = None,
) -> list[tuple[list[Any], Any]]:
    """Follow a path and return every ``(concrete path, value)`` it points at.

    ``"*"`` expands to all keys of an object or all items of a list, so one path
    can give many results.  ``-1`` means the last item.

    One item that does not have the key never fails the whole call: those
    branches are collected in ``missing`` when a list is passed in.
    A fixed element that fits nothing at all raises :class:`ToolFailure` with
    the keys that do exist, so the LLM can correct itself in one turn.

    A field name sent where a list sits - ``["dto", "portfolioIds"]`` when
    ``dto`` is a list - is read as ``["dto", "*", "portfolioIds"]``, and the
    schema's own ``[*]`` / ``{*}`` written into a path as ``"*"``.  Both are
    tried only when the path would otherwise fail outright, so a path that
    works is never read differently; the rewrite is reported in ``notes``.

    Args:
        data: the dataset to walk.
        path: the path as a list of keys / indexes.
        missing: optional list that collects ``{"path", "reason"}`` for every
            branch that was skipped.
        notes: optional list that gets one line when the path was read in the
            forgiving way described above.
    """
    found: list[tuple[list[Any], Any]] = [([], data)]
    read_as: list[Any] = []  # the path as it was really followed
    rewritten = False
    for element in path:
        following: list[tuple[list[Any], Any]] = []
        if element == "*":
            following = _expand_all(found, missing)
            read_as.append("*")
        else:
            failures: list[tuple[list[Any], Any, ToolFailure]] = []
            for so_far, value in found:
                try:
                    following.append((so_far + [element], _step_into(value, element, so_far)))
                except ToolFailure as failure:
                    failures.append((so_far, value, failure))
            if not following and failures:
                following = _forgiving_step(found, element, failures, missing, read_as)
                if not following:
                    if missing is not None:
                        missing.extend({"path": so_far + [element], "reason": failure.message} for so_far, _, failure in failures)
                    raise failures[0][2]
                rewritten = True
            else:
                if missing is not None:
                    missing.extend({"path": so_far + [element], "reason": failure.message} for so_far, _, failure in failures)
                read_as.append(element)
        found = following
    if rewritten and notes is not None:
        notes.append(
            f"path {compact_json(list(path))} was read as {compact_json(read_as)}, i.e. every item of "
            "each list on the way; write \"*\" (all items) or an index after a list yourself"
        )
    return found


def _expand_all(found: list[tuple[list[Any], Any]], missing: list[dict] | None) -> list[tuple[list[Any], Any]]:
    """One ``"*"`` step: every key of each object and every item of each list."""
    following: list[tuple[list[Any], Any]] = []
    for so_far, value in found:
        if isinstance(value, dict):
            following.extend((so_far + [key], item) for key, item in value.items())
        elif isinstance(value, list):
            following.extend((so_far + [index], item) for index, item in enumerate(value))
        elif missing is not None:
            missing.append({"path": so_far, "reason": f"not a list or object ({type_name(value)})"})
    if not following:
        raise ToolFailure(
            "wildcard_no_match",
            f"\"*\" after {path_text(found[0][0])} matched nothing (there is no list or object there)",
            hint="check the shape with get_schema",
        )
    return following


def _forgiving_step(
    found: list[tuple[list[Any], Any]],
    element: Any,
    failures: list[tuple[list[Any], Any, ToolFailure]],
    missing: list[dict] | None,
    read_as: list[Any],
) -> list[tuple[list[Any], Any]]:
    """Read a path element that fitted nothing the way the model meant it.

    Called only when every branch failed, so it can never change a path that
    works.  Returns ``[]`` when neither reading fits either; the caller then
    raises the original error, unchanged.

    1. ``"[*]"`` / ``"{*}"`` - the schema text's notation copied into a path -
       means ``"*"``, as ``get_schema`` already reads it.
    2. A field name sent where a list sits is looked up in every item of that
       list: the model skipped the ``"*"``.  This is what happens when a
       response wraps its records in a list of one (``"dto": [{...}]``), which
       reads like a plain object in the schema.
    """
    if element in ("[*]", "{*}"):
        skipped_here: list[dict] = []
        try:
            following = _expand_all(found, skipped_here)
        except ToolFailure:
            return []
        if missing is not None:
            missing.extend(skipped_here)
        read_as.append("*")
        return following

    if not isinstance(element, str) or element == "*":
        return []
    try:
        int(element)
        return []  # a number written as text is an index, and that one was out of range
    except ValueError:
        pass
    if not any(isinstance(value, list) for _, value in found):
        return []

    following: list[tuple[list[Any], Any]] = []
    skipped: list[dict] = []
    for so_far, value in found:
        if not isinstance(value, list):
            continue
        for index, item in enumerate(value):
            try:
                following.append((so_far + [index, element], _step_into(item, element, so_far + [index])))
            except ToolFailure as failure:
                skipped.append({"path": so_far + [index, element], "reason": failure.message})
    if not following:
        return []
    if missing is not None:
        # Branches that were not lists keep their own reason; list items
        # without the key are reported exactly as an explicit "*" reports them.
        missing.extend(
            {"path": so_far + [element], "reason": failure.message}
            for so_far, value, failure in failures
            if not isinstance(value, list)
        )
        missing.extend(skipped)
    read_as.extend(["*", element])
    return following


def get_field(record: Any, field: Any) -> Any:
    """Read one field out of a record.

    ``field`` is either a name, a dotted name (``"goals.name"``) or a list of
    keys (``["goals", "name"]``) when a key itself contains a dot.
    Returns :data:`MISSING` when it is not there, which is different from a
    value of ``None``.
    """
    if isinstance(field, (list, tuple)):
        parts: list[Any] = list(field)
    elif isinstance(field, str) and "." in field and (not isinstance(record, dict) or field not in record):
        # A dotted name is a path, unless the record really has a key with a dot in it.
        parts = field.split(".")
    else:
        parts = [field]

    value: Any = record
    for part in parts:
        if isinstance(value, dict):
            if part in value:
                value = value[part]
                continue
            match = next((key for key in value if str(key) == str(part)), None)
            if match is None:
                return MISSING
            value = value[match]
        elif isinstance(value, list):
            try:
                index = int(part)
            except (TypeError, ValueError):
                # A dotted field over a list means "this field of every item".
                collected = [get_field(item, part) for item in value]
                collected = [item for item in collected if item is not MISSING]
                return collected if collected else MISSING
            if -len(value) <= index < len(value):
                value = value[index]
            else:
                return MISSING
        else:
            return MISSING
    return value


def field_label(field: Any) -> str:
    """How a field is written in messages and in result rows."""
    return ".".join(str(part) for part in field) if isinstance(field, (list, tuple)) else str(field)


# ---------------------------------------------------------------------------
# 7. Schema extraction
# ---------------------------------------------------------------------------

_TYPE_NAMES = {
    dict: "object",
    list: "list",
    str: "str",
    bool: "bool",
    int: "int",
    float: "float",
    type(None): "null",
}


def type_name(value: Any) -> str:
    """Short type name used everywhere in schemas and messages."""
    if isinstance(value, bool):
        return "bool"
    return _TYPE_NAMES.get(type(value), type(value).__name__)


def is_keyed_collection(value: dict) -> bool:
    """Is this dict a collection keyed by an ID rather than a fixed object?

    True when it has at least 3 entries, nearly all values are objects, and
    those objects have mostly the same fields - for example clients keyed by
    client ID.  A dict of named sections (``indices`` / ``fx`` / ``quotes``)
    has different fields per section and stays a normal object.
    """
    if len(value) < 3:
        return False
    sample = list(value.values())[:50]
    objects = [item for item in sample if isinstance(item, dict)]
    if len(objects) < max(2, int(0.8 * len(sample))):
        return False
    key_sets = [frozenset(item.keys()) for item in objects[:20] if item]
    if len(key_sets) < 2:
        return False
    base = key_sets[0]
    scores = []
    for other in key_sets[1:]:
        union = base | other
        if union:
            scores.append(len(base & other) / len(union))
    return bool(scores) and sum(scores) / len(scores) >= 0.6


class SchemaNode:
    """One place in the data shape, with everything we learned about it.

    List items are merged into a single child called ``[*]`` and the entries
    of a keyed collection into ``{*}``, so a list of 10,000
    records is described once, not 10,000 times.
    """

    __slots__ = (
        "label", "kinds", "seen", "children", "child_order", "examples", "distinct",
        "distinct_overflow", "num_min", "num_max", "len_min", "len_max", "items_total",
        "keyed", "keys_sample", "total_keys", "hidden_keys", "hidden_names", "flags", "sampled",
    )

    def __init__(self, label: str):
        self.label = label
        self.kinds: Counter = Counter()
        self.seen = 0
        self.children: dict[str, "SchemaNode"] = {}
        self.child_order: list[str] = []
        self.examples: list[Any] = []
        self.distinct: dict[Any, None] = {}
        self.distinct_overflow = False
        self.num_min: Decimal | None = None
        self.num_max: Decimal | None = None
        self.len_min: int | None = None
        self.len_max: int | None = None
        self.items_total = 0
        self.keyed = False
        self.keys_sample: list[str] = []
        self.total_keys = 0
        self.hidden_keys = 0
        self.hidden_names: set[str] = set()
        self.flags: set[str] = set()
        self.sampled = False

    def child(self, label: str) -> "SchemaNode":
        """Get (or create) the child node for ``label``."""
        node = self.children.get(label)
        if node is None:
            node = SchemaNode(label)
            self.children[label] = node
            self.child_order.append(label)
        return node

    def observe(self, value: Any) -> None:
        """Record one value seen at this place."""
        self.seen += 1
        if isinstance(value, float) and not math.isfinite(value):
            # NaN is how pandas writes "no value"; it has no place in a range.
            self.kinds["null"] += 1
            return
        kind = type_name(value)
        self.kinds[kind] += 1
        if isinstance(value, (dict, list)):
            if isinstance(value, list):
                length = len(value)
                self.len_min = length if self.len_min is None else min(self.len_min, length)
                self.len_max = length if self.len_max is None else max(self.len_max, length)
                self.items_total += length
            return
        if value is None:
            return

        if len(self.examples) < 3 and value not in self.examples:
            self.examples.append(value)
        if not self.distinct_overflow:
            self.distinct.setdefault(value if isinstance(value, (str, int, float, bool)) else str(value))
            if len(self.distinct) > 10:
                self.distinct_overflow = True
                self.distinct.clear()

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = Decimal(str(value))
            self.num_min = number if self.num_min is None else min(self.num_min, number)
            self.num_max = number if self.num_max is None else max(self.num_max, number)
        elif isinstance(value, str):
            length = len(value)
            self.len_min = length if self.len_min is None else min(self.len_min, length)
            self.len_max = length if self.len_max is None else max(self.len_max, length)
            # Flag text that is really a number, a date, or empty, so the LLM
            # knows it has to convert before comparing.
            if not value.strip():
                self.flags.add("empty strings")
            elif _ISO_DATE_RE.fullmatch(value.strip()):
                self.flags.add("date-like text")
            elif to_number(value).status == "ok":
                self.flags.add("numbers stored as text")


_LATE_FIELD = "only in records past the sample"
_HIDDEN_NAMES_KEPT = 5_000


def build_schema(data: Any, sample_size: int = 500, max_keys: int = 50) -> SchemaNode:
    """Describe the shape of ``data``.

    The walk uses an explicit stack, never recursion, so very deep JSON cannot
    hit Python's recursion limit.  Long lists and big keyed
    collections are sampled: the counts reported are real, the field details
    come from the first ``sample_size`` items, and the node is marked as
    sampled so the rendered schema says so.  The keys of the items past the
    sample are still read, so a field that only later records have (bonds
    after five hundred equities, say) is listed too, flagged as rare.

    Args:
        data: any JSON-like value (dict, list or scalar).
        sample_size: how many items of one list / collection are looked at.
        max_keys: how many keys of one plain object are described.
    """
    root = SchemaNode("root")
    stack: list[tuple[SchemaNode, Any]] = [(root, data)]
    # (node of the items, the items past the sample), read once the sample
    # is done, so the fields the sample showed are already known.
    tails: list[tuple[SchemaNode, list[Any]]] = []
    while stack or tails:
        if not stack:
            node, items = tails.pop()
            _add_late_fields(node, items, max_keys, stack)
            continue
        node, value = stack.pop()
        node.observe(value)
        if isinstance(value, dict):
            keys = list(value.keys())
            node.total_keys = max(node.total_keys, len(keys))
            if is_keyed_collection(value):
                node.keyed = True
                node.keys_sample = [str(key) for key in keys[:max_keys]]
                child = node.child("{*}")
                if len(keys) > sample_size:
                    node.sampled = True
                    tails.append((child, [value[key] for key in keys[sample_size:]]))
                # Pushed last-first so they are read in data order: examples and
                # value lists then follow the data.
                for key in reversed(keys[:sample_size]):
                    stack.append((child, value[key]))
            else:
                hidden = keys[max_keys:]
                if hidden:
                    node.hidden_keys = max(node.hidden_keys, len(hidden))
                    room = _HIDDEN_NAMES_KEPT - len(node.hidden_names)
                    node.hidden_names.update(str(key) for key in hidden[: max(0, room)])
                for key in keys[:max_keys]:
                    stack.append((node.child(str(key)), value[key]))
        elif isinstance(value, list):
            if value:
                child = node.child("[*]")
                if len(value) > sample_size:
                    node.sampled = True
                    tails.append((child, value[sample_size:]))
                for item in reversed(value[:sample_size]):
                    stack.append((child, item))
    return root


def _add_late_fields(node: SchemaNode, items: list[Any], max_keys: int, stack: list) -> None:
    """Add the fields that only the items past the sample have.

    Only keys are read, so this stays cheap on a long list.  A new field is
    described from its first value and flagged, so the model knows it is
    rare rather than reading its single value as the whole story.
    """
    known = set(node.children) | node.hidden_names
    for item in items:
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            label = str(key)
            if label in known:
                continue
            known.add(label)
            if len(node.children) >= max_keys:
                node.hidden_keys += 1
                if len(node.hidden_names) < _HIDDEN_NAMES_KEPT:
                    node.hidden_names.add(label)
                continue
            child = node.child(label)
            child.flags.add(_LATE_FIELD)
            stack.append((child, value))


def _kinds_text(node: SchemaNode) -> str:
    """``str`` for one type, ``int 7, str 1, null 2`` when the field varies."""
    if not node.kinds:
        return "unknown"
    if len(node.kinds) == 1:
        return next(iter(node.kinds))
    return ", ".join(f"{kind} {count}" for kind, count in node.kinds.most_common())


def _example_text(value: Any) -> str:
    """One example value, shortened so a long text field cannot fill the prompt."""
    if isinstance(value, str):
        shown = value if len(value) <= 40 else value[:37] + "..."
        return f'"{shown}"'
    return str(value)


def _summary_text(node: SchemaNode, parent_seen: int) -> str:
    """The one-line description of a field: types, presence, values, range."""
    parts = [_kinds_text(node)]

    if node.kinds.get("list"):
        if node.len_min is not None:
            length = f"{node.len_min}" if node.len_min == node.len_max else f"{node.len_min}..{node.len_max}"
            parts[0] = f"list[{length}]"
        item = node.children.get("[*]")
        if item is not None:
            parts[0] += " of " + _kinds_text(item)

    if node.keyed:
        count = node.total_keys
        shown = ", ".join(node.keys_sample[:5])
        more = f", +{count - 5} more" if count > 5 else ""
        parts.append(f"keyed collection of {count} records ({shown}{more})")

    if parent_seen and node.seen < parent_seen and _LATE_FIELD not in node.flags:
        parts.append(f"in {node.seen}/{parent_seen}")

    numeric = node.num_min is not None
    listable = (
        node.distinct
        and not node.distinct_overflow
        and len(node.distinct) <= 10
        and not node.children
        and not numeric
    )
    if listable:
        # In the order the data has them, not sorted: the values of two fields
        # of the same records (ids and names) then line up with each other.
        values = [str(value) for value in node.distinct]
        parts.append("values: " + " | ".join(values))
    elif numeric:
        low, high = number_out(node.num_min, True), number_out(node.num_max, True)
        parts.append(f"{low}" if low == high else f"range {low} .. {high}")
    elif node.examples and not node.children:
        parts.append("e.g. " + ", ".join(_example_text(value) for value in node.examples[:3]))

    if node.flags:
        parts.append("(" + "; ".join(sorted(node.flags)) + ")")
    if node.sampled:
        parts.append("(details from a sample)")

    return "  ".join(parts)


def render_schema(
    node: SchemaNode,
    title: str,
    max_depth: int = 6,
    token_budget: int | None = None,
    indent: str = "  ",
) -> str:
    """Turn a schema node into the text the LLM reads.

    When ``token_budget`` is given and the text is too long, fewer levels are
    shown and the parts left out are marked ``... N more fields, use
    get_schema`` - nothing is cut silently.
    """
    depth = max_depth
    while True:
        text = _render_once(node, title, depth, indent)
        if token_budget is None or depth <= 1 or estimate_tokens(text) <= token_budget:
            return text
        depth -= 1


def _render_once(root: SchemaNode, title: str, max_depth: int, indent: str) -> str:
    """Render the tree once at a fixed depth, breadth first, without recursion."""
    header = f"{title}: {_summary_text(root, 0)}" if title else _summary_text(root, 0)
    if root.kinds.get("list") and root.items_total:
        header += f"  ({root.items_total} items)"
    lines = [header]

    # Stack entries: (node, prefix shown to the LLM, indent level, depth, parent "seen")
    stack: list[tuple[SchemaNode, str, int, int, int]] = []

    def push_children(node: SchemaNode, prefix: str, level: int, depth: int) -> None:
        children = [(label, node.children[label]) for label in node.child_order]
        for label, child in reversed(children):
            if label in ("{*}", "[*]"):
                new_prefix = f"{prefix}{label}" if prefix else label
            else:
                new_prefix = f"{prefix}.{label}" if prefix and not prefix.endswith("]") and not prefix.endswith("}") else (
                    f"{prefix}.{label}" if prefix else label
                )
            stack.append((child, new_prefix, level, depth, node.seen))

    push_children(root, "", 1, 1)

    while stack:
        node, prefix, level, depth, parent_seen = stack.pop()
        # A "{*}" / "[*]" node that only groups fields adds nothing on its own:
        # its type is already on the parent line, so we go straight to its fields.
        container_only = node.label in ("{*}", "[*]") and node.children and len(node.kinds) == 1
        if not container_only:
            lines.append(f"{indent * level}{prefix}: {_summary_text(node, parent_seen)}")
        if not node.children:
            continue
        if depth >= max_depth:
            hidden = _count_fields(node)
            if hidden:
                lines.append(f"{indent * (level + 1)}... {hidden} more fields, use get_schema")
            continue
        collapse = node.label in ("{*}", "[*]")
        push_children(node, prefix, level if collapse else level + 1, depth + 1)
        if node.hidden_keys:
            lines.append(f"{indent * (level + 1)}... {node.hidden_keys} more keys, use get_schema")
    return "\n".join(lines)


def _count_fields(node: SchemaNode) -> int:
    """How many fields sit under this node (used for the '... N more' marker)."""
    total = 0
    stack = [node]
    while stack:
        current = stack.pop()
        for label in current.child_order:
            child = current.children[label]
            if label not in ("{*}", "[*]"):
                total += 1
            stack.append(child)
    return total


def schema_node_at(root: SchemaNode, path: Sequence[Any]) -> SchemaNode | None:
    """Find the schema node for a data path.

    A path element is translated to the shape it belongs to: any list index
    becomes ``[*]`` and any key of a keyed collection becomes ``{*}``.
    """
    node = root
    for element in path:
        if node.keyed and "{*}" in node.children:
            node = node.children["{*}"]
            continue
        # "0" and 0 mean the same thing to the data walker, so they have to
        # mean the same thing here; a real key named "0" still wins.
        if (
            isinstance(element, int)
            or element == "*"
            or (isinstance(element, str) and element.lstrip("-").isdigit() and element not in node.children)
        ):
            if "[*]" in node.children:
                node = node.children["[*]"]
                continue
            if "{*}" in node.children:
                node = node.children["{*}"]
                continue
            return None
        key = str(element)
        if key in node.children:
            node = node.children[key]
        elif "[*]" in node.children and key in node.children["[*]"].children:
            node = node.children["[*]"].children[key]
        else:
            return None
    return node


# Field names that identify a record, used for the context of a search match.
IDENTITY_FIELDS = ("id", "name", "code", "symbol", "title", "key", "label", "ticker")


# ---------------------------------------------------------------------------
# 8. Search index
# ---------------------------------------------------------------------------


@dataclass
class IndexEntry:
    """One searchable thing in a dataset: a key name or a scalar value."""

    path: tuple
    kind: Literal["key", "value"]
    text: str
    words: str
    value: Any


class SearchIndex:
    """Flat index of every key and value of a dataset, built once and reused.

    Fuzzy matching runs over the *distinct* texts only, so a key such as
    ``symbol`` that appears 10,000 times is scored once.
    """

    def __init__(self, data: Any, limit: int = 400_000):
        self.entries: list[IndexEntry] = []
        self.by_text: dict[str, list[int]] = {}
        self.by_words: dict[str, list[int]] = {}
        self.by_number: dict[Decimal, list[int]] = {}
        self.container_kind: dict[tuple, str] = {}
        self.truncated = False
        self._build(data, limit)

    def _add(self, entry: IndexEntry) -> None:
        position = len(self.entries)
        self.entries.append(entry)
        self.by_text.setdefault(entry.text, []).append(position)
        if entry.words and entry.words != entry.text:
            self.by_words.setdefault(entry.words, []).append(position)
        if entry.kind == "value":
            number = to_number(entry.value)
            if number.status == "ok":
                self.by_number.setdefault(number.value, []).append(position)

    def _build(self, data: Any, limit: int) -> None:
        stack: list[tuple[tuple, Any]] = [((), data)]
        while stack:
            path, value = stack.pop()
            if len(self.entries) >= limit:
                self.truncated = True
                return
            if isinstance(value, dict):
                self.container_kind[path] = "keyed" if is_keyed_collection(value) else "object"
                for key, child in value.items():
                    child_path = path + (key,)
                    if self.container_kind[path] == "object":
                        text = normalise_text(key)
                        self._add(IndexEntry(child_path, "key", text, normalise_text(split_key_words(key)), key))
                    else:
                        # In a keyed collection the key is an ID: index it as a value too.
                        text = normalise_text(key)
                        self._add(IndexEntry(child_path, "key", text, text, key))
                    stack.append((child_path, child))
            elif isinstance(value, list):
                self.container_kind[path] = "list"
                for index, item in enumerate(value):
                    stack.append((path + (index,), item))
            elif value is not None:
                text = normalise_text(value)
                if text:
                    self._add(IndexEntry(path, "value", text, text, value))

    def record_path(self, path: tuple) -> tuple:
        """Nearest ancestor that is a record.

        Walks up from the match to the closest object that is an item of a list
        or an entry of a keyed collection.  When there is none, the direct
        parent object is used.
        """
        for cut in range(len(path), 0, -1):
            candidate = path[:cut]
            parent = path[:cut - 1]
            if self.container_kind.get(parent) in ("list", "keyed") and self.container_kind.get(
                candidate
            ) in ("object", "keyed"):
                return candidate
        return path[:-1]


# ---------------------------------------------------------------------------
# 9. Shaping values for the LLM
# ---------------------------------------------------------------------------

_MAX_TEXT_CHARS = 400


def shape_value(value: Any, depth: int, fields: Sequence[Any] | None = None, max_text: int = _MAX_TEXT_CHARS) -> tuple[Any, bool]:
    """Cut a value down to what the LLM asked for.

    Nested parts deeper than ``depth`` come back as a stub such as
    ``{"_type": "object", "_keys": 12}``, so the LLM can go deeper only where
    it needs to.  Long text is cut with a visible marker; nothing disappears
    silently.

    Returns:
        The shaped value and ``True`` when something was shortened.
    """
    trimmed = False

    if isinstance(value, dict):
        if depth <= 0:
            return {"_type": "object", "_keys": len(value)}, True
        out: dict[str, Any] = {}
        wanted = [field_label(name) for name in fields] if fields else None
        for key, item in value.items():
            if wanted is not None and str(key) not in wanted:
                continue
            shaped, item_trimmed = shape_value(item, depth - 1, None, max_text)
            out[str(key)] = shaped
            trimmed = trimmed or item_trimmed
        if wanted:
            for name in wanted:
                if name not in out:
                    nested = get_field(value, name)
                    if nested is not MISSING:
                        shaped, item_trimmed = shape_value(nested, depth - 1, None, max_text)
                        out[name] = shaped
                        trimmed = trimmed or item_trimmed
        return out, trimmed

    if isinstance(value, list):
        if depth <= 0:
            return {"_type": "list", "_items": len(value)}, True
        out_list = []
        for item in value:
            shaped, item_trimmed = shape_value(item, depth - 1, fields, max_text)
            out_list.append(shaped)
            trimmed = trimmed or item_trimmed
        return out_list, trimmed

    if isinstance(value, str) and len(value) > max_text:
        return value[:max_text] + f"... (+{len(value) - max_text:,} chars)", True

    return value, False


def plain_fields(record: Any) -> list[str]:
    """The fields of a record that are single values (no nested list or object)."""
    if not isinstance(record, dict):
        return []
    return [str(key) for key, value in record.items() if not isinstance(value, (dict, list))]


def prepare_data(data: Any, drop_nulls: bool = False, exclude: Sequence[str] = ()) -> tuple[Any, dict[str, Any]]:
    """A copy of ``data`` without null fields and without excluded keys.

    API responses carry fields that are always null and whole sections no
    question needs (links, audit trails, paging metadata).  Removing them once,
    before the run, keeps them out of the schema and out of every tool result.
    Only object keys are removed, never list items, so a position in a list
    keeps its meaning.  The caller's data is left untouched.

    Args:
        data: any JSON-like value.
        drop_nulls: remove keys whose value is ``None`` or a float NaN.
        exclude: key names, removed at any depth, or dotted paths from the
            root where ``*`` matches any key or index, removed only there.

    Returns:
        The new data, and ``{"null_fields": n, "excluded": {entry: n}}`` for
        what was removed (empty when nothing was asked for).
    """
    names = {str(item) for item in exclude if "." not in str(item)}
    patterns = [str(item).split(".") for item in exclude if "." in str(item)]
    if not drop_nulls and not names and not patterns:
        return data, {}
    null_fields = 0
    excluded: Counter = Counter()
    holder: list[Any] = [None]
    # (container to write into, slot in it, value to copy, path - only kept when a pattern needs it)
    stack: list[tuple[Any, Any, Any, tuple]] = [(holder, 0, data, ())]
    while stack:
        parent, slot, value, path = stack.pop()
        if isinstance(value, dict):
            copy: dict[Any, Any] = {}
            parent[slot] = copy
            for key, item in value.items():
                child_path = path + (key,) if patterns else ()
                if str(key) in names:
                    excluded[str(key)] += 1
                    continue
                matched = next((".".join(p) for p in patterns if _path_matches(p, child_path)), None)
                if matched:
                    excluded[matched] += 1
                    continue
                if drop_nulls and _is_null(item):
                    null_fields += 1
                    continue
                copy[key] = None  # holds the key's place, so the order stays as it was
                stack.append((copy, key, item, child_path))
        elif isinstance(value, list):
            items: list[Any] = [None] * len(value)
            parent[slot] = items
            for index, item in enumerate(value):
                stack.append((items, index, item, path + (index,) if patterns else ()))
        else:
            parent[slot] = value
    return holder[0], {"null_fields": null_fields, "excluded": dict(excluded)}


def _path_matches(pattern: Sequence[str], path: Sequence[Any]) -> bool:
    """Does a dotted exclude pattern (``data.*.audit``) name exactly this path?"""
    return len(pattern) == len(path) and all(
        part == "*" or part == str(element) for part, element in zip(pattern, path)
    )


# ---------------------------------------------------------------------------
# 10. The data store
# ---------------------------------------------------------------------------

# get_schema describes this many keys of one object, so a field past
# schema_max_keys (which only keeps the system prompt small) can still be found.
_FULL_SCHEMA_KEYS = 1000


class Dataset:
    """One dataset held in memory, with its schema and search index built on demand."""

    def __init__(
        self,
        name: str,
        data: Any,
        config: JsonAgentConfig,
        source: str | None = None,
        removed: Mapping[str, Any] | None = None,
    ):
        self.name = name
        self.data = data
        self.config = config
        self.source = source
        # What prepare_data took out before the run, for the debug output.
        self.removed = dict(removed or {})
        self._schema: SchemaNode | None = None
        self._full_schema: SchemaNode | None = None
        self._index: SearchIndex | None = None
        self._tokens: int | None = None

    @property
    def schema(self) -> SchemaNode:
        """The shape of this dataset, built once and then reused."""
        if self._schema is None:
            self._schema = build_schema(
                self.data,
                sample_size=self.config.schema_sample_size,
                max_keys=self.config.schema_max_keys,
            )
        return self._schema

    @property
    def full_schema(self) -> SchemaNode:
        """The shape ``get_schema`` reads: every key of a wide object.

        The system prompt keeps to ``schema_max_keys`` per object and says how
        many keys it left out; this is where the model then finds them.  When
        nothing was left out it is the same tree.
        """
        if self._full_schema is None:
            if self.config.schema_max_keys >= _FULL_SCHEMA_KEYS or not _has_hidden_keys(self.schema):
                self._full_schema = self.schema
            else:
                self._full_schema = build_schema(
                    self.data,
                    sample_size=self.config.schema_sample_size,
                    max_keys=_FULL_SCHEMA_KEYS,
                )
        return self._full_schema

    @property
    def index(self) -> SearchIndex:
        """The search index of this dataset, built on the first search."""
        if self._index is None:
            self._index = SearchIndex(self.data, limit=self.config.search_index_limit)
        return self._index

    @property
    def whole_tokens(self) -> int:
        """How many tokens the whole dataset would cost if it were sent as it is."""
        if self._tokens is None:
            self._tokens = estimate_tokens(self.data)
        return self._tokens

    def schema_text(self, token_budget: int | None = None, max_depth: int | None = None) -> str:
        """The schema as the text shown in the system prompt."""
        return render_schema(
            self.schema,
            f'dataset "{self.name}"',
            max_depth=max_depth or self.config.schema_max_depth,
            token_budget=token_budget,
        )

    def record_count(self) -> int | None:
        """Number of records, when the dataset is a list or a keyed collection."""
        if isinstance(self.data, list):
            return len(self.data)
        if isinstance(self.data, dict) and self.schema.keyed:
            return len(self.data)
        return None

    def card(self, schema_tokens: int) -> str:
        """One line for the dataset catalog shown to the LLM.

        The sizes are added up by Python before the LLM sees them, so the
        decision of how to work never depends on the model doing arithmetic.
        """
        records = self.record_count()
        shape = "keyed collection" if self.schema.keyed else type_name(self.data)
        count = f"{records} records" if records is not None else shape
        source = f" | from {self.source}" if self.source else ""
        return (
            f"- {self.name:<16} schema {short_tokens(schema_tokens)} | data {short_tokens(self.whole_tokens)}"
            f" | {count} ({shape}){source}"
        )


def short_tokens(count: int) -> str:
    """``1.1k`` style token counts for the prompt."""
    if count >= 1000:
        return f"{count / 1000:.1f}k"
    return str(count)


def _has_hidden_keys(root: SchemaNode) -> bool:
    """Did the schema leave out any key of a wide object?"""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.hidden_keys:
            return True
        stack.extend(node.children.values())
    return False


class DataStore:
    """All datasets of one run, plus the results saved by ``save_as``.

    Everything stays in memory; nothing is written to disk or to a database.
    """

    def __init__(self, datasets: Mapping[str, Any], config: JsonAgentConfig):
        if not datasets:
            raise ToolFailure("invalid_argument", "no data was given to the agent")
        self.config = config
        self._lock = threading.Lock()
        self.datasets: dict[str, Dataset] = {}
        for name, value in datasets.items():
            if isinstance(value, Dataset) and value.name == name:
                self.datasets[name] = value  # already prepared, with its schema and index
            elif isinstance(value, Dataset):
                self.datasets[name] = Dataset(name, value.data, config, value.source, value.removed)
            else:
                self.datasets[name] = make_dataset(name, value, config)
        # The datasets the caller gave.  save_as may never replace one: every
        # later call on that name would silently read the saved rows instead.
        self.given = {normalise_text(name) for name in self.datasets}

    @property
    def names(self) -> list[str]:
        return list(self.datasets)

    def get(self, name: str | None) -> Dataset:
        """Find a dataset by name.

        The name may be left out when there is only one dataset.  An unknown
        name gives a clear error listing the names that do exist.
        """
        if name is None:
            if len(self.datasets) == 1:
                return next(iter(self.datasets.values()))
            raise ToolFailure(
                "invalid_argument",
                "there is more than one dataset, so 'dataset' is required",
                hint="datasets: " + ", ".join(self.names),
            )
        if name in self.datasets:
            return self.datasets[name]
        match = next((key for key in self.datasets if normalise_text(key) == normalise_text(name)), None)
        if match:
            return self.datasets[match]
        raise ToolFailure(
            "dataset_not_found",
            f"there is no dataset called {name!r}",
            hint="datasets: " + ", ".join(self.names) + _suggest(name, self.names),
        )

    def save(self, name: str, rows: list[dict]) -> Dataset:
        """Keep a tool result as a new dataset so later calls can use it.

        ``query_records`` and ``join_records`` accept a ``save_as`` name, so
        a multi-step analysis can filter, save, and then aggregate the saved
        rows without pushing them through the LLM.  A name the caller gave a
        dataset is refused; an earlier saved result may be replaced.
        """
        if normalise_text(name) in self.given:
            raise ToolFailure(
                "invalid_argument",
                f"{name!r} is one of the given datasets, so save_as cannot replace it",
                hint="choose a new name for save_as",
            )
        dataset = Dataset(name, rows, self.config, source="saved result")
        with self._lock:
            self.datasets[name] = dataset
        return dataset


def make_dataset(name: str, data: Any, config: JsonAgentConfig, source: str | None = None) -> Dataset:
    """A :class:`Dataset`, with the config's ``drop_null_fields`` and
    ``exclude_fields`` applied once, before anything reads it."""
    removed: dict[str, Any] = {}
    if config.drop_null_fields or config.exclude_fields:
        data, removed = prepare_data(data, config.drop_null_fields, config.exclude_fields)
    return Dataset(name, data, config, source=source, removed=removed)


def _suggest(wanted: str, options: Sequence[str]) -> str:
    """`` | did you mean: x`` when something close exists, otherwise empty."""
    close = did_you_mean(wanted, options)
    return " | did you mean: " + ", ".join(close) if close else ""
