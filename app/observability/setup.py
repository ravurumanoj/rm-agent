"""Tracer setup for Arize AX (or any OTLP collector such as a local Phoenix), done once per process.

    config = ObservabilityConfig(service_name="rm-agent", project_name="rm-agent",
                                 backend="arize", space_id="...", api_key="...")
    setup_observability(config)      # at startup; never raises, returns False when tracing stays off
    shutdown_observability()         # at shutdown; flushes buffered spans

Without setup (or when disabled) every span helper still works and simply records nothing.

The provider is private, never the global OpenTelemetry one: only spans created through this package are exported,
so HTTP/framework auto-instrumentation in the runtime (which uses the global provider) never reaches Arize AX.
"""

from __future__ import annotations

import logging
import os
import socket
import time
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlparse

from openinference.semconv.resource import ResourceAttributes
from opentelemetry import trace
from opentelemetry.sdk.environment_variables import OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor

from app.observability.context import NO_CORRELATION_ID, current_query_context
from app.observability.conventions import Attr

log = logging.getLogger(__name__)

BACKEND_ARIZE = "arize"  # Arize AX through arize.otel.register (space id + API key)
BACKEND_OTLP = "otlp"  # any OTLP/HTTP collector, e.g. a local Phoenix at http://127.0.0.1:6006/v1/traces
TRACER_NAME = "app.observability"


@dataclass(frozen=True)
class ObservabilityConfig:
    enabled: bool = True
    service_name: str = "llm-app"
    service_version: str = ""
    project_name: str = "default"
    backend: str = BACKEND_ARIZE
    endpoint: str = ""  # arize: optional regional/private endpoint; otlp: collector URL (required)
    space_id: str = ""
    api_key: str = ""
    headers: dict[str, str] = field(default_factory=dict)  # extra OTLP headers (otlp backend)
    certificate_file: str = ""  # CA bundle for TLS-intercepting proxies (otlp backend)
    # What spans record of prompts, responses and tool payloads: full | short | partial | off (see content.py).
    content_mode: str = "full"
    content_edge_chars: int = 200  # short mode: characters kept at each end of every text
    llm_provider_label: str = ""  # overrides llm.provider so it matches the Arize AX cost config
    tiktoken_estimates: bool = False  # estimate missing token counts with tiktoken instead of ~4 chars/token
    instrument_langchain: bool = False  # LangChain auto-instrumentation; off when the app writes its own spans
    # Attributes one span may hold. OpenTelemetry's default is 128 and, once full, it silently drops the OLDEST ones
    # (session.id, the span kind, the model name). A long agent run's LLM span (every message and tool call as its
    # own attribute, plus llm.tools) passes 128, hence the higher default; OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT wins.
    max_span_attributes: int = 1024


@dataclass
class _State:
    config: ObservabilityConfig = field(default_factory=lambda: ObservabilityConfig(enabled=False))
    provider: Any = None
    tracer: Any = None
    # Spans this process has produced. The exporter is a batch processor on its own thread, so these are the only
    # numbers the app itself can state: how much it handed over, not what the backend accepted.
    spans_started: int = 0
    spans_ended: int = 0


_state = _State()


def get_config() -> ObservabilityConfig:
    return _state.config


def get_tracer() -> trace.Tracer:
    """The tracer of this package's own provider. Before setup it is the global tracer: a no-op unless something
    (e.g. a test) installed a global provider, so instrumented code never needs an "is tracing on" check."""
    if _state.tracer is not None:
        return _state.tracer
    return trace.get_tracer(TRACER_NAME)


class QueryContextSpanProcessor(SpanProcessor):
    """Stamps correlation id, session id and user id on every span at start, including library spans.

    It is also where this package can say what it is producing: every span is counted, and under DEBUG each one
    is logged as it ends with its name, status, duration and attribute count. That is the answer to "is anything
    actually being traced", which is otherwise only visible in the backend, long after the fact.
    """

    def on_start(self, span: Span, parent_context: Any = None) -> None:
        _state.spans_started += 1
        context = current_query_context()
        if context.correlation_id != NO_CORRELATION_ID:
            span.set_attribute(Attr.CORRELATION_ID, context.correlation_id)
        if context.session_id:
            span.set_attribute(Attr.SESSION_ID, context.session_id)
        if context.user_id:
            span.set_attribute(Attr.USER_ID, context.user_id)
        if context.user_name:
            span.set_attribute(Attr.USER_NAME, context.user_name)
        if context.user_email:
            span.set_attribute(Attr.USER_EMAIL, context.user_email)

    def on_end(self, span: ReadableSpan) -> None:
        _state.spans_ended += 1
        if not log.isEnabledFor(logging.DEBUG):
            return None
        context = span.get_span_context()
        started, ended = span.start_time, span.end_time
        log.debug(
            "[OBS] span_ended name=%s status=%s duration_ms=%s attributes=%s events=%s trace_id=%s span_id=%s",
            span.name, span.status.status_code.name,
            int((ended - started) / 1_000_000) if started and ended else -1,
            len(span.attributes or {}), len(span.events or ()),
            format(context.trace_id, "032x"), format(context.span_id, "016x"),
        )
        return None

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


def setup_observability(config: ObservabilityConfig) -> bool:
    """Create and register the tracer provider. Idempotent; never raises."""
    if _state.provider is not None:
        return True
    _state.config = replace(config, content_mode=_content_mode(config.content_mode))
    config = _state.config
    if not config.enabled:
        log.info("[OBS] disabled")
        return False
    # Read by the provider when it is created (arize.otel.register takes no span limits), so set it first.
    os.environ.setdefault(OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT, str(config.max_span_attributes))
    try:
        provider = _arize_provider(config) if config.backend == BACKEND_ARIZE else _otlp_provider(config)
    except Exception:
        log.exception("[OBS] setup_failed backend=%s; continuing untraced", config.backend)
        return False
    if provider is None:
        return False

    provider.add_span_processor(QueryContextSpanProcessor())
    _state.provider = provider
    _state.tracer = provider.get_tracer(TRACER_NAME)
    if config.instrument_langchain:
        _instrument_langchain(provider)
    log.info(
        "[OBS] ready backend=%s project=%s endpoint=%s content_mode=%s langchain_instrumented=%s "
        "max_span_attributes=%s",
        config.backend, config.project_name, config.endpoint or "default", config.content_mode,
        config.instrument_langchain, os.environ.get(OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT),
    )
    return True


def _content_mode(configured: Any) -> str:
    """The content mode to work with, warning when the configured value is not one (content.py is imported here,
    not at module level: it reads this module's get_config())."""
    from app.observability.content import CONTENT_MODE_SPELLINGS, CONTENT_MODES, resolve_content_mode

    mode = resolve_content_mode(configured)
    if str(configured).strip().lower() not in CONTENT_MODE_SPELLINGS:
        log.warning(
            "[OBS] content_mode_unknown value=%s; using %s (modes: %s)", configured, mode, ", ".join(CONTENT_MODES)
        )
    return mode


def shutdown_observability(timeout_millis: int = 5000) -> None:
    """Flush buffered spans (the batch processor holds them in memory) and stop the provider."""
    provider = _state.provider
    if provider is None:
        log.debug("[OBS] shutdown_skipped reason=not_started")
        return
    started = time.perf_counter()
    flushed = False
    try:
        flushed = bool(provider.force_flush(timeout_millis=timeout_millis))
        provider.shutdown()
    except Exception:
        log.warning("[OBS] flush_failed; buffered spans may be lost", exc_info=True)
    # The counts are what this process handed to the exporter. spans_started above spans_ended means spans were
    # still open at shutdown (an interrupted turn); flushed=false means the exporter did not finish sending.
    log.info(
        "[OBS] shutdown backend=%s project=%s spans_started=%s spans_ended=%s flushed=%s duration_ms=%s",
        _state.config.backend, _state.config.project_name, _state.spans_started, _state.spans_ended, flushed,
        int((time.perf_counter() - started) * 1000),
    )
    _state.provider = None
    _state.tracer = None


def _arize_provider(config: ObservabilityConfig) -> Any:
    from arize.otel import Transport, register

    if not (config.space_id and config.api_key):
        log.warning("[OBS] not_started backend=arize reason=missing_space_id_or_api_key")
        return None
    options: dict[str, Any] = {
        "space_id": config.space_id,
        "api_key": config.api_key,
        "project_name": config.project_name,
        "set_global_tracer_provider": False,  # private provider: see the module docstring
        "batch": True,
    }
    if config.endpoint:
        options.update(endpoint=config.endpoint, transport=Transport.HTTP)
    return register(**options)


def _otlp_provider(config: ObservabilityConfig) -> Any:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    if not config.endpoint:
        log.warning("[OBS] not_started backend=otlp reason=missing_endpoint")
        return None
    if _is_local(config.endpoint) and not _reachable(config.endpoint):
        log.warning("[OBS] not_started backend=otlp reason=local_collector_unreachable endpoint=%s", config.endpoint)
        return None

    resource = Resource.create(
        {
            "service.name": config.service_name,
            "service.version": config.service_version,
            ResourceAttributes.PROJECT_NAME: config.project_name,
        }
    )
    provider = TracerProvider(resource=resource)
    exporter = OTLPSpanExporter(
        endpoint=config.endpoint, headers=config.headers or None, certificate_file=config.certificate_file or None
    )
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def _instrument_langchain(provider: Any) -> None:
    try:
        from openinference.instrumentation.langchain import LangChainInstrumentor

        LangChainInstrumentor().instrument(tracer_provider=provider)
    except Exception:
        log.warning("[OBS] langchain_instrumentation_unavailable", exc_info=True)


def _is_local(endpoint: str) -> bool:
    return (urlparse(endpoint).hostname or "") in {"127.0.0.1", "localhost"}


def _reachable(endpoint: str, timeout: float = 0.25) -> bool:
    parsed = urlparse(endpoint)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((parsed.hostname, port), timeout=timeout):
            return True
    except OSError:
        return False
