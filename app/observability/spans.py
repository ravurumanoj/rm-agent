"""Span helpers for the query root, workflow steps, agents and tool calls (LLM calls are in llm.py).

    with start_trace(input_value=question) as root:          # one query: always the root of a new trace
        with start_span(SpanName.node("orchestrator"), graph_node="orchestrator") as span:
            ...
            set_attributes(span, {Attr.DECISION_INTENT: "data_request"})

    with start_tool_span("get_portfolio_summary", {"portfolio_id": "1111"}) as span:
        result = await tool(...)
        record_tool_result(span, output=result)

Spans are always real objects (no-ops when tracing is off), so callers never check for None. An exception or a
cancellation (e.g. a timeout) that escapes a span marks it as failed automatically; use record_failure for failures
that are handled, so the span says where and why it failed. A span that ends without a failure gets the OK status.

Spans opened with graph_node are nodes of the agent graph Arize AX draws (OpenInference graph.node.id / parent_id):
the parent is the nearest enclosing graph node, and app.graph.step numbers the nodes of a query in start order.
Each span is its own node: graph.node.name is the graph_node given, graph.node.id is that name the first time in a
query and name#2, name#3, ... after that. Arize AX merges spans that share an id, so parallel calls of one tool (one
per portfolio) or an agent re-run on a replan would otherwise show as one node with their latencies added up.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
from typing import Any, Mapping

from openinference.instrumentation import get_input_attributes, get_output_attributes
from openinference.semconv.trace import OpenInferenceMimeTypeValues, SpanAttributes, ToolAttributes
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, Status, StatusCode

from app.observability.content import capture_content, content_value, is_query_span, mark_query_span, reset_query_span
from app.observability.conventions import Attr, SpanKind, SpanName
from app.observability.setup import get_tracer
from app.observability.usage import track_token_usage

log = logging.getLogger(__name__)

_PRIMITIVES = (str, bool, int, float)
_MAX_HTTP_BODY_CHARS = 2000
_QUERY_TOTALS_PREFIX = "app.query"  # the root's token totals: app.query.token_count.*, app.query.llm_call_count


@dataclass(frozen=True)
class _GraphPosition:
    """The nearest enclosing graph node (its unique id), and the step counter and node ids of the current query."""

    node: str = ""
    steps: Iterator[int] | None = None
    seen: dict[str, int] | None = None  # graph node name -> how many spans of this query used it so far


def _unique_node_id(name: str, seen: dict[str, int] | None) -> str:
    """graph.node.id of a new span: the name the first time in a query, then name#2, name#3, ..."""
    if seen is None:  # outside a query (no root span): nothing to tell apart
        return name
    seen[name] = seen.get(name, 0) + 1
    return name if seen[name] == 1 else f"{name}#{seen[name]}"


_graph_position: ContextVar[_GraphPosition] = ContextVar("observability_graph_position", default=_GraphPosition())


def set_attributes(span: Span, attributes: Mapping[str, Any]) -> None:
    """Set attributes, skipping None; lists of primitives stay lists, anything else is stored as JSON text."""
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, _PRIMITIVES):
            span.set_attribute(key, value)
        elif isinstance(value, (list, tuple)) and all(isinstance(item, _PRIMITIVES) for item in value):
            span.set_attribute(key, list(value))
        else:
            span.set_attribute(key, json.dumps(value, default=str))


def set_current_attributes(attributes: Mapping[str, Any]) -> None:
    """Add attributes to the span that is current right now (for code that does not hold the span)."""
    set_attributes(trace.get_current_span(), attributes)


@contextmanager
def start_span(
    name: str,
    *,
    kind: str = SpanKind.CHAIN,
    attributes: Mapping[str, Any] | None = None,
    input_value: Any = None,
    graph_node: str | None = None,
    new_trace: bool = False,
) -> Generator[Span]:
    """A timed span, nested under the current one; new_trace makes it the root of a new trace instead.

    input_value is recorded as the content mode allows (content.py): new_trace is the query's own span, the only
    one "partial" records. graph_node makes the span a node of the agent graph.
    """
    position = _GraphPosition(steps=itertools.count(), seen={}) if new_trace else _graph_position.get()
    # Failures are recorded below rather than by OpenTelemetry, so they read well and cancellations count too.
    with get_tracer().start_as_current_span(
        name, context=Context() if new_trace else None, record_exception=False, set_status_on_exception=False
    ) as span:
        set_attributes(span, {SpanAttributes.OPENINFERENCE_SPAN_KIND: kind, **(attributes or {})})
        value = content_value(input_value, query_level=new_trace)
        if value is not None:
            set_attributes(span, get_input_attributes(value, mime_type=_mime_type(value)))
        if graph_node:
            node_id = _unique_node_id(graph_node, position.seen)
            set_attributes(
                span,
                {
                    Attr.GRAPH_NODE_ID: node_id,
                    Attr.GRAPH_NODE_NAME: graph_node,
                    Attr.GRAPH_NODE_PARENT_ID: position.node or None,
                    Attr.GRAPH_STEP: next(position.steps) if position.steps is not None else None,
                },
            )
            position = replace(position, node=node_id)  # children point at this exact span, not a namesake
        token = _graph_position.set(position)
        # The query's own span, so the content mode can record its output ("partial") while skipping what is inside.
        content_token = mark_query_span(span) if new_trace else None
        try:
            yield span
        except (Exception, asyncio.CancelledError) as exc:
            if not _has_failed(span):  # keep a failure the code already explained with record_failure
                record_failure(span, exc)
            raise
        else:
            if not _has_failed(span):  # a handled failure (record_failure) keeps its ERROR status
                span.set_status(Status(StatusCode.OK))
        finally:
            _reset(_graph_position, token)
            if content_token is not None:
                reset_query_span(content_token)


@contextmanager
def start_trace(
    name: str = SpanName.QUERY, *, input_value: Any = None, attributes: Mapping[str, Any] | None = None
) -> Generator[Span]:
    """The root span of one query, always the root of a new trace even when a span is current (e.g. the HTTP request
    span a background task inherits), so the trace's latency, input and output are the query's own.

    It is the span the "partial" content mode records the query's input and output on, the one level that mode
    exposes. It is also the root node of the agent graph, and it carries the query's token totals over all its LLM calls
    (app.query.token_count.prompt / .completion / .total, app.query.llm_call_count), also when the query fails.
    Bind query_context first, so it carries session.id and user.id.
    """
    with start_span(
        name, kind=SpanKind.CHAIN, attributes=attributes, input_value=input_value, graph_node=name, new_trace=True
    ) as span, track_token_usage() as usage:
        try:
            yield span
        finally:
            set_attributes(span, usage.attributes(_QUERY_TOTALS_PREFIX))


def start_agent_span(
    agent: str,
    *,
    input_value: Any = None,
    attributes: Mapping[str, Any] | None = None,
    graph_node: str | None = None,
):
    """An AGENT span (agent.name), a node of the agent graph named graph_node (default: the agent)."""
    return start_span(
        SpanName.agent(agent),
        kind=SpanKind.AGENT,
        attributes={Attr.AGENT_NAME: agent, **(attributes or {})},
        input_value=input_value,
        graph_node=graph_node or agent,
    )


def start_tool_span(
    tool: str,
    arguments: Mapping[str, Any] | None = None,
    definition: Mapping[str, Any] | None = None,
    call_id: str | None = None,
    *,
    attributes: Mapping[str, Any] | None = None,
):
    """A TOOL span, a node of the agent graph under the calling agent, with the keys the Arize AX tool view reads:
    tool.name; tool.description and tool.json_schema from definition (the tool in the OpenAI tool format, when known);
    tool.id, the model's tool_call id, which links the span to the LLM call that asked for it; and the arguments
    as tool.parameters and as input.value (JSON). The definition is static, not client data, so it is recorded in
    every content mode; the arguments as the mode allows (content.py)."""
    arguments = dict(arguments or {})
    function = (definition or {}).get("function") or {}
    return start_span(
        SpanName.tool(tool),
        kind=SpanKind.TOOL,
        attributes={
            SpanAttributes.TOOL_NAME: tool,
            SpanAttributes.TOOL_DESCRIPTION: function.get("description") or None,
            ToolAttributes.TOOL_JSON_SCHEMA: dict(definition) if definition else None,
            SpanAttributes.TOOL_ID: call_id or None,
            SpanAttributes.TOOL_PARAMETERS: content_value(arguments),
            **(attributes or {}),
        },
        input_value=arguments,  # a dict, so input.mime_type is application/json
        graph_node=tool,
    )


def record_output(span: Span, output: Any, *, readable: bool = False) -> None:
    """The span's output, as the content mode allows (content.py). readable=True records a dict, list or model as
    indented, YAML-like text instead of JSON, so long multi-line texts inside it keep their line breaks.
    output.mime_type is application/json for a dict, a list or a text that is JSON (e.g. a tool result), as Arize AX
    expects; the same holds for a span's input."""
    query_level = is_query_span(span)
    if output is None or not capture_content(query_level=query_level):
        return
    try:
        value = content_value(_readable_text(output) if readable else output, query_level=query_level)
        if value is None:
            return
        set_attributes(span, get_output_attributes(value, mime_type=_mime_type(value)))
    except Exception:  # tracing must never fail the work it describes
        log.warning("[OBS] output_not_recorded span=%s", getattr(span, "name", "-"), exc_info=True)


def _mime_type(value: Any) -> OpenInferenceMimeTypeValues | None:
    """application/json for a text that is JSON; None lets OpenInference infer it (JSON for a dict or a list, plain
    text otherwise)."""
    return OpenInferenceMimeTypeValues.JSON if isinstance(value, str) and _is_json_text(value) else None


def _is_json_text(text: str) -> bool:
    """A JSON object or array written as text."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        json.loads(stripped)
    except (ValueError, RecursionError):
        return False
    return True


def record_tool_result(
    span: Span,
    *,
    output: Any = None,
    error: str | None = None,
    error_kind: str | None = None,
    attempts: int = 1,
    no_data: bool = False,
) -> None:
    """Outcome of a tool call: output, or a handled error with its kind; attempts > 1 means it was retried."""
    set_attributes(
        span,
        {
            Attr.RETRY_ATTEMPTS: attempts,
            Attr.STATUS: "error" if error else ("no_data" if no_data else "ok"),
            Attr.ERROR_KIND: error_kind,
        },
    )
    if error:
        record_failure(span, error, kind=error_kind)
    else:
        record_output(span, output)


def record_failure(
    span: Span,
    error: BaseException | str,
    *,
    where: str = "",
    kind: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> None:
    """Mark the span failed and say where and why, so the failure reads on its own in Arize AX.

    Records the ERROR status "<where>: <what>", an exception event (with the stack trace when an exception is given),
    error.type, app.error.kind / app.error.where, the HTTP status and body an exception carries, and the message as
    the span's output when it has none. Keep client data out of `where`: the status, the message and the events are
    recorded in every content mode, only the response body follows the mode (content.py). Never raises: it runs
    inside error handlers, where it must not replace the failure.
    """
    try:
        exc = error if isinstance(error, BaseException) else None
        if kind is None and isinstance(exc, asyncio.CancelledError):
            kind = "cancelled"
        message = f"{where}: {_describe(error)}" if where else _describe(error)
        span.set_status(Status(StatusCode.ERROR, message[:500]))
        if exc is not None:
            span.record_exception(exc, attributes={"exception.message": message})
        else:
            span.add_event("exception", {"exception.type": kind or "error", "exception.message": message})
        http_status, http_body = _http_details(exc)
        set_attributes(
            span,
            {
                Attr.ERROR_TYPE: type(exc).__name__ if exc is not None else (kind or "error"),
                Attr.ERROR_KIND: kind,
                Attr.ERROR_WHERE: where or None,
                Attr.ERROR_HTTP_STATUS: http_status,
                Attr.ERROR_HTTP_BODY: content_value(http_body, query_level=is_query_span(span)),
                **(attributes or {}),
            },
        )
        if not _has_output(span):
            set_attributes(span, get_output_attributes(f"ERROR: {message}"))
    except Exception:
        log.warning("[OBS] failure_not_recorded span=%s", getattr(span, "name", "-"), exc_info=True)


def record_current_failure(error: BaseException | str, *, where: str = "", kind: str | None = None) -> None:
    """record_failure on the span that is current right now (for code that does not hold the span)."""
    record_failure(trace.get_current_span(), error, where=where, kind=kind)


def record_retry(span: Span, attempt: int, error: BaseException, delay: float | None = None) -> None:
    """One failed attempt that is retried, as a span event: which attempt, why it failed (with the HTTP status when
    the error carries one) and the wait before the next. Never raises: it runs inside retry loops."""
    try:
        http_status, _ = _http_details(error)
        details = {
            "app.retry.attempt": attempt,
            "app.retry.delay_seconds": round(delay, 2) if delay is not None else None,
            Attr.ERROR_TYPE: type(error).__name__,
            Attr.ERROR_HTTP_STATUS: http_status,
            "exception.message": _describe(error)[:500],
        }
        span.add_event("retry", {key: value for key, value in details.items() if value is not None})
    except Exception:
        log.warning("[OBS] retry_not_recorded span=%s", getattr(span, "name", "-"), exc_info=True)


def record_current_retry(attempt: int, error: BaseException, delay: float | None = None) -> None:
    """record_retry on the span that is current right now (e.g. a tool call's span, from code that does not hold it)."""
    record_retry(trace.get_current_span(), attempt, error, delay)


def record_error(span: Span, exc: BaseException, *, kind: str | None = None, where: str = "") -> None:
    """A handled exception (record_failure with an exception)."""
    record_failure(span, exc, where=where, kind=kind)


def mark_error(span: Span, description: str) -> None:
    """A handled failure without an exception (record_failure with a message)."""
    record_failure(span, description)


def _describe(error: BaseException | str) -> str:
    """"<Type>: <message>", with a readable fallback when there is no message (e.g. TimeoutError()).

    A pydantic ValidationError is listed as field: problem only, without the rejected input values (which can hold
    client data from a model reply).
    """
    if isinstance(error, str):
        return error.strip() or "failed without details"
    if isinstance(error, asyncio.CancelledError):
        return "CancelledError: stopped before it finished (timeout, client disconnect or shutdown)"
    if type(error).__name__ == "ValidationError" and callable(getattr(error, "errors", None)):
        try:
            problems = error.errors()
            listed = "; ".join(
                f"{'.'.join(str(part) for part in problem.get('loc', ())) or 'value'}: {problem.get('msg', '')}"
                for problem in problems[:5]
            )
            return f"ValidationError: {len(problems)} invalid field(s): {listed}"
        except Exception:
            pass
    text = str(error).strip() or ("timed out" if isinstance(error, TimeoutError) else "no error message")
    return f"{type(error).__name__}: {text}"


def json_text(value: Any) -> str:
    """A dict, list or model as indented JSON text, for a span value whose shape matters more than its prose.

    _mime_type tags it application/json, so Arize AX renders it as a structured, collapsible document instead of a
    wall of text, and the indentation keeps it readable wherever the raw attribute is shown. Prefer _readable_text
    when the value is mostly one long text, whose line breaks JSON escapes onto a single line.
    """
    return json.dumps(value, indent=2, ensure_ascii=False, default=_json_default)


def _json_default(value: Any) -> Any:
    """Whatever json.dumps cannot encode: a pydantic model as its JSON dict, anything else as its text."""
    plain = _plain(value)
    return plain if plain is not value else str(value)


def _readable_text(value: Any) -> str:
    """A dict, list or model as indented, YAML-like text: multi-line strings keep their line breaks (JSON would escape
    them onto one long line), nested values are indented."""
    return "\n".join(_readable_lines(value, ""))


def _readable_lines(value: Any, indent: str) -> Iterator[str]:
    value = _plain(value)
    if isinstance(value, Mapping):
        entries = [(f"{key}:", item) for key, item in value.items()]
    elif isinstance(value, (list, tuple)):
        entries = [("-", item) for item in value]
    else:
        for line in str(value).splitlines() or [""]:
            yield f"{indent}{line}"
        return
    for label, item in entries:
        item = _plain(item)
        if _is_inline(item):
            yield f"{indent}{label} {item if isinstance(item, str) else json.dumps(item, default=str, ensure_ascii=False)}"
        else:
            yield f"{indent}{label}"
            yield from _readable_lines(item, indent + "  ")


def _plain(value: Any) -> Any:
    """A pydantic model as its JSON-compatible dict; anything else unchanged."""
    dump = getattr(value, "model_dump", None)
    return dump(mode="json") if callable(dump) and not isinstance(value, type) else value


def _is_inline(value: Any) -> bool:
    """Short enough for one line: a scalar, a one-line string, an empty container or a list of such scalars."""
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        return "\n" not in value
    if isinstance(value, (Mapping, list, tuple)) and not value:
        return True
    return isinstance(value, (list, tuple)) and all(
        item is None or isinstance(item, (bool, int, float)) or (isinstance(item, str) and "\n" not in item)
        for item in value
    )


def _http_details(exc: BaseException | None) -> tuple[int | None, str | None]:
    """HTTP status and response body an HTTP/SDK client error carries (httpx, openai and unique_sdk spellings)."""
    if exc is None:
        return None, None
    response = getattr(exc, "response", None)
    candidates = (getattr(exc, "status_code", None), getattr(exc, "http_status", None), getattr(response, "status_code", None))
    status = next((value for value in candidates if isinstance(value, int)), None)
    body = getattr(exc, "http_body", None) or getattr(exc, "body", None)
    if body is None and response is not None:
        try:
            body = response.text
        except Exception:  # e.g. a streamed response that was never read
            body = None
    if body is not None and not isinstance(body, str):
        body = json.dumps(body, default=str)
    return status, (body[:_MAX_HTTP_BODY_CHARS] if body else None)


def _has_failed(span: Span) -> bool:
    status = getattr(span, "status", None)
    return status is not None and status.status_code is StatusCode.ERROR


def _has_output(span: Span) -> bool:
    return bool((getattr(span, "attributes", None) or {}).get(SpanAttributes.OUTPUT_VALUE))


def _reset(var: ContextVar, token: Token) -> None:
    try:
        var.reset(token)
    except ValueError:  # closed from another context (e.g. an abandoned stream generator): nothing to restore
        pass
