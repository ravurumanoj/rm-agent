"""What a span records of prompts, inputs and outputs: one switch with four modes (ObservabilityConfig.content_mode).

    full     everything: prompts, inputs, outputs and tool arguments, in full
    short    the same, with every text trimmed to its first and last content_edge_chars characters
    partial  the query's own input and output only; nothing from the nodes, agents, tools and LLM calls inside it
    off      no prompts, inputs or outputs at all

Whatever the mode, a span keeps everything that is not client data: its name, kind, graph position, model, token
counts, latency, decision and quality attributes, its status, and its failure messages, retries and events. Only
the values that can carry client data pass through here:

    if (value := content_value(payload)) is not None:    # None: this mode records nothing here
        set_attributes(span, get_input_attributes(value))

The query's own span marks itself (mark_query_span in start_span), so "partial" can tell the query level from
everything inside it. Trimming matches the log lines' preview (app/components/text_preview.py), except that line
breaks are kept: Arize AX renders them.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from typing import Any, Mapping

from app.observability.setup import get_config

log = logging.getLogger(__name__)

CONTENT_FULL = "full"
CONTENT_SHORT = "short"
CONTENT_PARTIAL = "partial"
CONTENT_OFF = "off"
CONTENT_MODES = (CONTENT_FULL, CONTENT_SHORT, CONTENT_PARTIAL, CONTENT_OFF)

# Every spelling an operator may write; a plain on/off (also a bool from an older config) reads as full/off.
CONTENT_MODE_SPELLINGS = {
    **{mode: mode for mode in CONTENT_MODES},
    "true": CONTENT_FULL,
    "1": CONTENT_FULL,
    "yes": CONTENT_FULL,
    "on": CONTENT_FULL,
    "all": CONTENT_FULL,
    "false": CONTENT_OFF,
    "0": CONTENT_OFF,
    "no": CONTENT_OFF,
    "none": CONTENT_OFF,
}


def resolve_content_mode(value: Any, default: str = CONTENT_FULL) -> str:
    """One of CONTENT_MODES for whatever was configured; default for an unknown value (setup warns about it)."""
    return CONTENT_MODE_SPELLINGS.get(str(value).strip().lower(), default)


def content_mode() -> str:
    """The mode in effect (setup_observability resolves it once; unset means full, as before this switch)."""
    return resolve_content_mode(get_config().content_mode)


def capture_content(*, query_level: bool = False) -> bool:
    """Whether content is recorded here at all. query_level is the query's own span (start_trace), the only place
    "partial" records anything; it is false for every span inside the query."""
    mode = content_mode()
    if mode == CONTENT_OFF:
        return False
    if mode == CONTENT_PARTIAL:
        return query_level
    return True


def content_value(value: Any, *, query_level: bool = False) -> Any:
    """value as this mode records it (trimmed in short mode), or None when this mode records nothing here."""
    if value is None or not capture_content(query_level=query_level):
        return None
    if content_mode() != CONTENT_SHORT:
        return value
    try:
        return shorten(value, get_config().content_edge_chars)
    except Exception:  # never record untrimmed content when short was asked for
        log.warning("[OBS] content_not_trimmed; the value is left out", exc_info=True)
        return None


def trim_text(text: str, edge_chars: int) -> str:
    """The first and last edge_chars characters, naming what was cut in between; unchanged when already short."""
    if edge_chars <= 0 or len(text) <= 2 * edge_chars:
        return text
    return f"{text[:edge_chars]} ...[{len(text) - 2 * edge_chars} chars omitted]... {text[-edge_chars:]}"


def shorten(value: Any, edge_chars: int) -> Any:
    """Every text inside value trimmed, with the structure kept, so JSON stays JSON in Arize AX."""
    if isinstance(value, str):
        return trim_text(value, edge_chars)
    if isinstance(value, Mapping):
        return {key: shorten(item, edge_chars) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [shorten(item, edge_chars) for item in value]
    dump = getattr(value, "model_dump", None)  # a pydantic model: trim the texts in its fields
    if callable(dump) and not isinstance(value, type):
        return shorten(dump(mode="json"), edge_chars)
    return value


_query_span_id: ContextVar[int] = ContextVar("observability_query_span_id", default=0)


def mark_query_span(span: Any) -> Token:
    """Mark span as the query's own span for its block; reset with reset_query_span."""
    return _query_span_id.set(_span_id(span))


def reset_query_span(token: Token) -> None:
    try:
        _query_span_id.reset(token)
    except ValueError:  # closed from another context (e.g. an abandoned stream generator): nothing to restore
        pass


def is_query_span(span: Any) -> bool:
    """True for the query's own span, false for every span inside it (and whenever tracing records nothing)."""
    marked = _query_span_id.get()
    return bool(marked) and _span_id(span) == marked


def _span_id(span: Any) -> int:
    """The span's id, 0 for a non-recording span (tracing off) or anything that is not a span."""
    get_context = getattr(span, "get_span_context", None)
    if not callable(get_context):
        return 0
    try:
        return get_context().span_id
    except Exception:
        return 0
