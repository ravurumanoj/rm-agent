from __future__ import annotations

import asyncio
import time
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from typing import Any, AsyncIterator, Callable, Optional, Sequence

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage

from app.components.messages import extract_text, tool_definition
from app.components.resilience import RetryStats, classify_error
from app.config import settings
from app.constants import (
    LLM_CALL_DEADLINE_RESERVE_SECONDS,
    LLM_CALL_MIN_TIMEOUT_SECONDS,
    LLM_CALL_TIMEOUT_SECONDS,
    LLM_PROVIDER_UNIQUE,
)
from app.services.llm_core import (
    ProviderUnavailableError,
    active_provider,
    build_model_chain,
    configure_proxy_env,
    create_service_for_model,
    invoke_with_retry,
    parse_fallback_models,
    provider_for_model,
    resolve_primary_model,
)
from app.services.observability import configure_observability
from app.components.llm_call_context import current_llm_call_name
from app.observability import (
    Attr,
    normalize_token_usage,
    record_failure,
    record_llm_response,
    record_retry,
    set_attributes,
    start_llm_span,
)
from app.utils.logger import logger, preview
from app.utils.timeouts import remaining_seconds


def token_usage(result: Any) -> dict[str, int] | None:
    """Provider-reported usage from a LangChain message (usage_metadata or response_metadata), if any."""
    metadata = getattr(result, "response_metadata", None) or {}
    for candidate in (getattr(result, "usage_metadata", None), metadata.get("token_usage"), metadata.get("usage")):
        usage = normalize_token_usage(candidate)
        if usage:
            return usage
    return None


def finish_reason(result: Any) -> str | None:
    """Why the model stopped (e.g. "stop", "length", "tool_calls"), when the provider reports it."""
    metadata = getattr(result, "response_metadata", None) or {}
    reason = metadata.get("finish_reason") or metadata.get("stop_reason")
    return str(reason) if reason else None


def _fallback_note(next_model: str) -> str:
    return f"falling back to {next_model}" if next_model else "no fallback model left"


def call_timeout() -> float:
    """How long one LLM call may take: its own limit, or what is left of the live deadline when that is sooner.

    Which of the two ends the call decides what survives it. A timeout here is an ordinary failure: the retry
    and the fallback chain both see it, and the step keeps whatever it had already gathered. The node's own
    deadline instead cancels the step outright — CancelledError is a BaseException, so nothing retries it,
    nothing falls back, and the agent node's fallback reports that none of its data is available.
    """
    left = remaining_seconds(reserve=LLM_CALL_DEADLINE_RESERVE_SECONDS)
    if left is None:  # no deadline set (the REST entrypoints open none)
        return LLM_CALL_TIMEOUT_SECONDS
    return max(LLM_CALL_MIN_TIMEOUT_SECONDS, min(LLM_CALL_TIMEOUT_SECONDS, left))


def _record_llm_failure(span: Any, exc: Exception, *, model: str, provider: str, then: str, attempts: int = 0) -> None:
    """Why a model call failed and what the router does next, on its LLM span (which also names model and provider)."""
    record_failure(
        span,
        exc,
        where=f"LLM call to {model} ({provider}) failed; {then}",
        kind=classify_error(exc).value,
        attributes={Attr.RETRY_ATTEMPTS: attempts or None},
    )


# Model requested for the current turn (e.g. the webhook's modelChoice); empty means use the configured chain.
_requested_model: ContextVar[str] = ContextVar("llm_requested_model", default="")


@contextmanager
def use_primary_model(model: str) -> Generator[None]:
    """Make `model` the primary for every LLM call inside the block; the configured models stay as fallbacks."""
    token = _requested_model.set((model or "").strip())
    try:
        yield
    finally:
        _requested_model.reset(token)


def requested_model() -> str:
    """The model the RM picked for this turn, or "" when they picked none.

    For callers that do not go through the router: the admin agent forwards it to the CLM assistant.
    """
    return _requested_model.get()


def node_model() -> str:
    """Model configured for the node making the current call, or "" when none is.

    NODE_MODEL_OVERRIDES is keyed by graph node, exactly the keys NODE_TIMEOUT_OVERRIDES uses, so one node can
    be pinned to its own model without touching any other. An LLM call's name carries its node first
    ("final_agent", "orchestrator.routing"), so the node is whatever comes before the first dot. Read with
    getattr so a config that does not define the setting simply has no overrides.
    """
    node = current_llm_call_name().split(".", 1)[0]
    overrides = getattr(settings, "NODE_MODEL_OVERRIDES", None) or {}
    return str(overrides.get(node, "")).strip()


class LLMRouter:
    """Route LLM calls across a model chain with fallback; each model goes to the provider that serves it."""

    def __init__(
        self,
        models: list[str],
        bound_tools: Optional[list] = None,
        service_factory: Optional[Callable] = None,
        max_retries: Optional[int] = None,
        base_delay: Optional[float] = None,
        backoff_multiplier: Optional[float] = None,
        max_delay: Optional[float] = None,
        provider: Optional[str] = None,
        pin_provider: bool = False,
    ) -> None:
        self._models = list(models)
        self._bound_tools = list(bound_tools or [])
        self._tool_definitions: list[dict[str, Any]] | None = None  # the bound tools for llm.tools, built once
        self._cache: dict[str, Any] = {}
        # Preferred provider; with pin_provider every model goes to it without a lookup.
        self._provider = (provider or settings.LLM_PROVIDER).strip().lower()
        self._pin_provider = pin_provider
        self._model_providers: dict[str, str] = {}
        self._service_factory = service_factory
        self._max_retries = settings.LLM_MAX_RETRIES if max_retries is None else max_retries
        self._base_delay = settings.LLM_RETRY_BASE_DELAY if base_delay is None else base_delay
        self._backoff_multiplier = (
            settings.LLM_RETRY_BACKOFF_MULTIPLIER if backoff_multiplier is None else backoff_multiplier
        )
        self._max_delay = settings.LLM_RETRY_MAX_DELAY if max_delay is None else max_delay

    def _chain(self) -> list[str]:
        """Models to try for this call, in order: the node's own model when one is configured for it, then the
        turn's requested model, then the configured chain.

        Each of the first two may be empty and is then simply left out, so a node with no override and a turn
        with no requested model get the configured chain exactly as before. Whatever comes first is only the
        primary: the models behind it stay as fallbacks, so a pinned model that fails still falls back.
        """
        preferred = [model for model in (node_model(), _requested_model.get()) if model]
        if not preferred:
            return self._models
        return list(dict.fromkeys([*preferred, *self._models]))

    def _provider_for(self, model: str) -> str:
        if self._pin_provider:
            return self._provider
        if model not in self._model_providers:
            self._model_providers[model] = provider_for_model(model, self._provider)
        return self._model_providers[model]

    def _traced_tools(self) -> list[dict[str, Any]]:
        """The tools offered to the model in the OpenAI tool format, shown on each LLM span as llm.tools."""
        if self._tool_definitions is None:
            definitions = (tool_definition(tool) for tool in self._bound_tools)
            self._tool_definitions = [definition for definition in definitions if definition]
        return self._tool_definitions

    def _svc(self, model: str):
        if model not in self._cache:
            tools = self._bound_tools or None
            if self._service_factory:
                self._cache[model] = self._service_factory(model, tools)
            else:
                self._cache[model] = create_service_for_model(model, tools, provider=self._provider_for(model))
        return self._cache[model]

    async def _invoke_one(self, model: str, messages: list[BaseMessage], *, next_model: str = "", **kwargs) -> AIMessage:
        provider = self._provider_for(model)
        started = time.perf_counter()
        stats = RetryStats(attempts=0)
        # One LLM span per call (provider clients add details to it). Each retried attempt is an event on it; a
        # failure records the model, the error kind and what the router does next.
        with start_llm_span(
            caller=current_llm_call_name(),
            model=model,
            provider=provider,
            messages=messages,
            tools=self._traced_tools(),
            attributes={"app.llm.max_retries": self._max_retries, "app.llm.fallback_model": model != self._chain()[0]},
        ) as span:
            # Every attempt is bounded (see call_timeout): without this the only thing that ends a call that
            # never comes back is the node or turn deadline, which arrives as a cancellation — a BaseException,
            # so it is not retried here, does not fall back to the next model, and takes the whole step down.
            timeout = call_timeout()
            # A call that never returns otherwise leaves nothing in the log at all: this is the line that says
            # which model a turn is stuck waiting on, and how long it may wait.
            logger.debug(
                "[LLM] call_started call=%s model=%s provider=%s messages=%s tools=%s max_retries=%s timeout_s=%.0f",
                current_llm_call_name() or "-", model, provider, len(messages), len(self._bound_tools),
                self._max_retries, timeout,
            )
            try:
                svc = self._svc(model)  # inside the span, so a client that cannot be built is a traced failure too
                bounded = lambda: asyncio.wait_for(svc.ainvoke(messages, **kwargs), timeout)
                if getattr(svc, "HANDLES_OWN_RETRY", False):
                    result = await bounded()
                else:
                    result = await invoke_with_retry(
                        bounded,
                        max_retries=self._max_retries,
                        base_delay=self._base_delay,
                        backoff_multiplier=self._backoff_multiplier,
                        max_delay=self._max_delay,
                        provider_name=model,
                        stats=stats,
                        on_retry=partial(record_retry, span),
                        # A model that has not answered in LLM_CALL_TIMEOUT_SECONDS will not answer the identical
                        # prompt any faster; the next model is the better use of what time is left.
                        retry_on_timeout=False,
                    )
            except Exception as exc:
                _record_llm_failure(
                    span, exc, model=model, provider=provider, then=_fallback_note(next_model), attempts=stats.attempts
                )
                raise
            tool_calls = getattr(result, "tool_calls", None) or []
            usage = token_usage(result)
            record_llm_response(
                span, output=result.content, usage=usage, messages=messages, tool_calls=tool_calls,
                finish_reason=finish_reason(result), model=model,
            )
            set_attributes(span, {"app.llm.tool_call_count": len(tool_calls), Attr.RETRY_ATTEMPTS: stats.attempts or None})
            logger.info(
                "[LLM] call_completed call=%s model=%s duration_ms=%s messages=%s tool_calls=%s tokens=%s output=%s",
                current_llm_call_name() or "-", model, int((time.perf_counter() - started) * 1000), len(messages),
                len(tool_calls), usage or "not reported", preview(extract_text(result.content)),
            )
            return result

    async def ainvoke(self, messages: list[BaseMessage], **kwargs) -> AIMessage:
        last_exc: Exception | None = None
        models = self._chain()
        for index, model in enumerate(models):
            next_model = models[index + 1] if index + 1 < len(models) else ""
            try:
                result = await self._invoke_one(model, messages, next_model=next_model, **kwargs)
                if model != models[0]:
                    logger.warning("[LLM] fallback_used call=%s model=%s primary=%s", current_llm_call_name() or "-", model, models[0])
                return result
            except ProviderUnavailableError as exc:
                logger.warning("[LLM] provider_unavailable call=%s model=%s error=%s", current_llm_call_name() or "-", model, exc)
                last_exc = exc
            except Exception as exc:
                logger.warning(
                    "[LLM] model_failed call=%s model=%s error=%s: %s; %s",
                    current_llm_call_name() or "-", model, type(exc).__name__, exc,
                    "trying the next model" if model != models[-1] else "no model left",
                )
                last_exc = exc
        logger.error("[LLM] all_models_failed call=%s models=%s", current_llm_call_name() or "-", models)
        raise last_exc or RuntimeError("All configured LLM models failed")

    async def astream(self, messages: list[BaseMessage], **kwargs) -> AsyncIterator[AIMessageChunk]:
        last_exc: Exception | None = None
        models = self._chain()
        for index, model in enumerate(models):
            yielded_any = False
            provider = self._provider_for(model)
            try:
                started = time.perf_counter()
                with start_llm_span(
                    caller=current_llm_call_name(),
                    model=model,
                    provider=provider,
                    messages=messages,
                    tools=self._traced_tools(),
                    attributes={"app.llm.stream": True, "app.llm.fallback_model": model != models[0]},
                ) as span:
                    collected_chunks: list[str] = []
                    logger.debug(
                        "[LLM] stream_started call=%s model=%s provider=%s messages=%s fallback=%s",
                        current_llm_call_name() or "-", model, provider, len(messages), model != models[0],
                    )
                    try:
                        async for chunk in self._svc(model).astream(messages, **kwargs):
                            content = getattr(chunk, "content", "")
                            if content and not collected_chunks:
                                ttft_ms = int((time.perf_counter() - started) * 1000)
                                set_attributes(span, {"app.llm.time_to_first_token_ms": ttft_ms})
                            if content:
                                collected_chunks.append(content if isinstance(content, str) else str(content))
                            yielded_any = True
                            yield chunk
                    except Exception as exc:
                        then = (
                            "the stream broke after output was sent, so no fallback"
                            if yielded_any
                            else _fallback_note(models[index + 1] if index + 1 < len(models) else "")
                        )
                        # Output already streamed was paid for, so record it before the failure: the span then
                        # reports the tokens the call actually spent (estimated, as a broken stream reports no
                        # usage) instead of none at all, and keeps the partial text as its output.
                        if collected_chunks:
                            record_llm_response(
                                span, output="".join(collected_chunks), messages=messages, model=model
                            )
                        _record_llm_failure(span, exc, model=model, provider=provider, then=then)
                        raise
                    if collected_chunks:
                        text = "".join(collected_chunks)
                        record_llm_response(
                            span, output=text, usage=token_usage(chunk), messages=messages,
                            finish_reason=finish_reason(chunk), model=model,
                        )
                        logger.info(
                            "[LLM] stream_completed call=%s model=%s duration_ms=%s fallback=%s output=%s",
                            current_llm_call_name() or "-", model, int((time.perf_counter() - started) * 1000),
                            model != models[0], preview(text),
                        )
                return
            except ProviderUnavailableError as exc:
                logger.warning("[LLM] provider_unavailable call=%s model=%s error=%s", current_llm_call_name() or "-", model, exc)
                last_exc = exc
            except Exception as exc:
                if yielded_any:
                    logger.error("[LLM] stream_failed_mid_output call=%s model=%s error=%s", current_llm_call_name() or "-", model, exc)
                    raise
                logger.warning(
                    "[LLM] stream_failed_before_output call=%s model=%s error=%s: %s",
                    current_llm_call_name() or "-", model, type(exc).__name__, exc,
                )
                last_exc = exc
        raise last_exc or RuntimeError("All configured LLM models failed during streaming")

    def native_stream_model(self) -> str:
        """The model Unique can stream the answer with: the chain's first model when Unique serves it, else "".

        LLMaaS models (and any other provider) return "", so their answers keep the normal call and the replay.
        """
        chain = self._chain()
        if not chain:
            return ""
        model = chain[0]
        return model if self._provider_for(model) == LLM_PROVIDER_UNIQUE else ""

    async def stream_to_chat(
        self,
        messages: list[BaseMessage],
        *,
        chat: Any,
        search_context: list[dict[str, Any]],
        timeout_ms: int | None = None,
    ) -> Any:
        """Real streaming: Unique runs the primary model and streams its answer straight into the RM's message.

        One attempt on the primary model only, no fallback chain here: the caller falls back to `ainvoke` (the full
        chain, then the replay) when this raises. Traced like any other LLM call.
        """
        from app.services.unique_streaming import stream_final_answer  # lazy: keeps the router free of chat imports

        model = self.native_stream_model()
        if not model:
            raise RuntimeError("native streaming needs a primary model served by Unique")
        started = time.perf_counter()
        with start_llm_span(
            caller=current_llm_call_name(),
            model=model,
            provider=LLM_PROVIDER_UNIQUE,
            messages=messages,
            attributes={"app.llm.stream": True, "app.llm.native_stream": True,
                        "app.llm.search_context_size": len(search_context)},
        ) as span:
            try:
                result = await stream_final_answer(
                    chat, messages, model=model, search_context=search_context, timeout_ms=timeout_ms
                )
            except Exception as exc:
                logger.warning(
                    "[LLM] native_stream_failed call=%s model=%s duration_ms=%s error=%s: %s; answering with the "
                    "normal call instead", current_llm_call_name() or "-", model,
                    int((time.perf_counter() - started) * 1000), type(exc).__name__, exc,
                )
                # The answer now comes from the normal call, so the span must stop claiming a native stream:
                # set at the start it would otherwise read true on every failed attempt.
                set_attributes(span, {"app.llm.native_stream": False})
                _record_llm_failure(span, exc, model=model, provider=LLM_PROVIDER_UNIQUE,
                                    then="answering with the normal call instead")
                raise
            delivered = bool((result.original_text or result.rendered_text).strip())
            record_llm_response(
                span, output=result.original_text or result.rendered_text,
                usage=normalize_token_usage(result.usage), messages=messages, model=model,
            )
            # Unique returned without raising, which is not the same as having answered: a result with no text is
            # discarded by the caller and the normal call writes the answer instead (FinalAgent._stream_natively).
            # The attribute follows the answer, not the call, so it is true only when the stream really produced one.
            set_attributes(span, {"app.llm.native_stream": delivered,
                                  "app.llm.native_stream.references": len(result.references),
                                  "app.llm.native_stream.stopped_by_user": result.stopped_by_user})
            logger.info(
                "[LLM] native_stream_completed call=%s model=%s duration_ms=%s references=%s output=%s",
                current_llm_call_name() or "-", model, int((time.perf_counter() - started) * 1000),
                len(result.references), preview(result.original_text or result.rendered_text),
            )
            return result

    def invoke(self, messages: list[BaseMessage], **kwargs) -> AIMessage:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop and loop.is_running():
            raise RuntimeError("LLMRouter.invoke() cannot run inside an active event loop; use ainvoke().")
        return asyncio.run(self.ainvoke(messages, **kwargs))

    def with_structured_output(self, schema: Any, **kwargs):
        svc = self._svc(self._chain()[0])
        if not hasattr(svc, "with_structured_output"):
            raise AttributeError("Primary provider does not support structured output")
        return svc.with_structured_output(schema, **kwargs)

    def bind_tools(self, tools: list, **kwargs) -> "LLMRouter":
        return LLMRouter(
            models=list(self._models),
            bound_tools=list(tools),
            service_factory=self._service_factory,
            max_retries=self._max_retries,
            base_delay=self._base_delay,
            backoff_multiplier=self._backoff_multiplier,
            max_delay=self._max_delay,
            provider=self._provider,
            pin_provider=self._pin_provider,
        )


def get_llm(
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    fallback_models: Optional[str | Sequence[str]] = None,
    bound_tools: Optional[list] = None,
    max_retries: Optional[int] = None,
    base_delay: Optional[float] = None,
    backoff_multiplier: Optional[float] = None,
    max_delay: Optional[float] = None,
) -> LLMRouter:
    """Build a lazy LLM router; omitted arguments come from settings.

    Without `provider`, each model goes to the provider that lists it (LLM_PROVIDER first); an explicit
    `provider` sends every model to that provider.
    """
    configure_proxy_env()
    configure_observability()

    pin_provider = provider is not None
    provider = active_provider(provider)
    model_chain = build_model_chain(resolve_primary_model(provider, model), parse_fallback_models(fallback_models))
    logger.info("[LLM] router_ready provider=%s primary=%s fallbacks=%s", provider, model_chain[0], model_chain[1:])

    return LLMRouter(
        models=model_chain,
        provider=provider,
        pin_provider=pin_provider,
        bound_tools=bound_tools,
        max_retries=max_retries,
        base_delay=base_delay,
        backoff_multiplier=backoff_multiplier,
        max_delay=max_delay,
    )
