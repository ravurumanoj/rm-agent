"""One LLM span per model call, with what Arize AX needs for cost: model, provider and token counts.

    with start_llm_span(caller="orchestrator.routing", model=model, provider="openai", messages=messages) as span:
        reply = await client.ainvoke(messages)
        record_llm_response(span, output=reply.content, usage=normalize_token_usage(reply.usage), messages=messages)

Arize AX prices every LLM span by matching llm.model_name (and llm.provider, if the cost config sets one) and
multiplying llm.token_count.prompt / .completion, then adds the spans up per trace; token counts on other spans are
not priced. When a provider returns no usage, counts are estimated and flagged with app.token_count.estimated so
real and estimated costs can be told apart. The span also carries llm.system, the tools offered to the model
(llm.tools, which Arize AX tool-calling evals read) and llm.finish_reason when the provider reports it.

Every call's counts are also added to the open token totals (usage.py), e.g. the query's root span. Inside
quiet_llm_spans() calls record content-free spans: model, tokens and latency, but no prompt or reply; inside
no_llm_spans() they record no span at all.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from typing import Any, Callable, Mapping, Sequence

from openinference.instrumentation import (
    get_llm_attributes,
    get_llm_token_count_attributes,
    infer_llm_system_from_model_name,
)
from openinference.semconv.trace import SpanAttributes
from opentelemetry.trace import INVALID_SPAN, Span

from app.observability.content import capture_content, content_value
from app.observability.conventions import Attr, SpanKind, SpanName
from app.observability.setup import get_config
from app.observability.spans import _describe, record_output, set_attributes, start_span
from app.observability.usage import add_failure_reason, add_token_usage

# Message.type of LangChain messages -> OpenInference role
_ROLE_BY_TYPE = {"system": "system", "human": "user", "ai": "assistant", "tool": "tool"}
# Usage key spellings seen across providers (OpenAI snake_case, Unique/Azure camelCase, LangChain usage_metadata)
# (plus this module's own "prompt" / "completion" / "total", so normalising twice is harmless)
_PROMPT_KEYS = ("prompt_tokens", "input_tokens", "promptTokens", "inputTokens", "prompt")
_COMPLETION_KEYS = ("completion_tokens", "output_tokens", "completionTokens", "outputTokens", "completion")
_TOTAL_KEYS = ("total_tokens", "totalTokens", "total")

_quiet: ContextVar[bool] = ContextVar("observability_quiet_llm_spans", default=False)
_no_span: ContextVar[bool] = ContextVar("observability_no_llm_spans", default=False)
_output_view: ContextVar[Callable[[str], str] | None] = ContextVar("observability_llm_output_view", default=None)


@contextmanager
def llm_output_view(view: Callable[[str], str]) -> Generator[None]:
    """LLM calls inside the block record their reply as view(reply), e.g. with citation markers resolved to the
    references they name, so the trace reads like what the user is shown. The caller still gets the model's text."""
    token = _output_view.set(view)
    try:
        yield
    finally:
        try:
            _output_view.reset(token)
        except ValueError:  # closed from another context: nothing to restore
            pass


@contextmanager
def no_llm_spans() -> Generator[None]:
    """LLM calls inside the block record no span at all, for the app's own housekeeping (e.g. summarising the chat
    history after the reply): work no user asked for, which would otherwise show up as a trace of its own."""
    token = _no_span.set(True)
    try:
        yield
    finally:
        try:
            _no_span.reset(token)
        except ValueError:  # closed from another context: nothing to restore
            pass


@contextmanager
def quiet_llm_spans() -> Generator[None]:
    """LLM calls inside the block record content-free spans: model, provider, token counts and latency (what Arize AX
    prices and times) but no prompt, reply or messages, e.g. the many internal calls of one map-reduce step, whose
    data is not traced. Their tokens count toward the open totals and the reasons of failed calls also go to the
    innermost one."""
    token = _quiet.set(True)
    try:
        yield
    finally:
        try:
            _quiet.reset(token)
        except ValueError:  # closed from another context: nothing to restore
            pass


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(item.get("text", "") if isinstance(item, dict) else str(item) for item in content)
    return str(content or "")


def to_openinference_messages(messages: Sequence[Any]) -> list[dict[str, Any]]:
    """LangChain messages (or {"role", "content"} dicts) as OpenInference messages, with the tool calls a reply
    asked for and the tool call id a tool result answers."""
    converted: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, Mapping):
            converted.append({"role": str(message.get("role", "user")), "content": message_text(message.get("content"))})
            continue
        item: dict[str, Any] = {"role": _role(message), "content": message_text(getattr(message, "content", ""))}
        if getattr(message, "tool_calls", None):
            item["tool_calls"] = to_openinference_tool_calls(message.tool_calls)
        if getattr(message, "tool_call_id", None):
            item["tool_call_id"] = str(message.tool_call_id)
        converted.append(item)
    return converted


def to_openinference_tool_calls(tool_calls: Sequence[Any]) -> list[dict[str, Any]]:
    """LangChain tool calls ({"id", "name", "args"}) in the OpenInference shape."""
    return [
        {"id": call.get("id"), "function": {"name": call.get("name"), "arguments": call.get("args") or {}}}
        for call in tool_calls
        if isinstance(call, Mapping)
    ]


def normalize_token_usage(usage: Any) -> dict[str, int] | None:
    """A provider usage block in any common spelling -> {"prompt", "completion", "total"}; None if absent."""
    if not isinstance(usage, Mapping):
        return None

    def first(keys: tuple[str, ...]) -> int | None:
        return next((usage[key] for key in keys if isinstance(usage.get(key), int)), None)

    prompt, completion, total = first(_PROMPT_KEYS), first(_COMPLETION_KEYS), first(_TOTAL_KEYS)
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    counts = {"prompt": prompt, "completion": completion, "total": total}
    counts = {key: value for key, value in counts.items() if value is not None}
    return counts or None


def estimate_token_usage(messages: Sequence[Any], output: str) -> dict[str, int]:
    """Approximate counts using the OpenAI chat format overhead (about 4 tokens per message, 2 for the reply)."""
    prompt = sum(_count_tokens(message_text(_content(message))) + 4 for message in messages) + 2
    completion = _count_tokens(output)
    return {"prompt": prompt, "completion": completion, "total": prompt + completion}


def llm_system(model: str) -> str | None:
    """What llm.system records, which is what Arize AX reads to place a model.

    infer_llm_system_from_model_name recognises only the hosted families it ships with, and only at the START of
    the name, so an on-prem deployment name is left without a system and the model shows as unrecognised. Fall
    back to the model name itself: on-prem that deployment is the system, so it is the honest value and nothing
    about it has to be guessed or kept in step with a provider list.
    """
    inferred = infer_llm_system_from_model_name(model)
    return inferred.value if inferred is not None else (model or "").strip().lower() or None


@contextmanager
def start_llm_span(
    *,
    caller: str,
    model: str,
    provider: str,
    messages: Sequence[Any],
    tools: Sequence[Mapping[str, Any]] | None = None,
    invocation_parameters: Mapping[str, Any] | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> Generator[Span]:
    """The LLM span for one model call, named llm.<caller> (e.g. llm.portfolio_agent.step_2). tools are the tools
    offered to the model, in the OpenAI tool format (llm.tools). Its input.value is the task (_task_text), the whole
    conversation is llm.input_messages, both as the content mode allows (content.py: never in "off" or "partial",
    trimmed in "short"). Inside quiet_llm_spans() it records no content; inside no_llm_spans() there is no span."""
    if _no_span.get():  # nothing is recorded for this call, so nothing is built for it either
        yield INVALID_SPAN
        return
    quiet = _quiet.get()
    caller = caller or "call"
    llm_attributes = get_llm_attributes(
        provider=get_config().llm_provider_label or provider,
        system=llm_system(model),
        model_name=model,
        invocation_parameters={"model": model, **(invocation_parameters or {})},
        input_messages=content_value(to_openinference_messages(messages)) if capture_content() and not quiet else None,
        tools=_llm_tools(tools),
    )
    with start_span(
        SpanName.llm(caller),
        kind=SpanKind.LLM,
        attributes={
            **llm_attributes,
            Attr.LLM_CALL: caller,
            Attr.GRAPH_NODE: caller.split(".", 1)[0],
            Attr.METADATA: {"llm_call": caller, "graph_node": caller.split(".", 1)[0]},
            **(attributes or {}),
        },
        input_value=_task_text(messages) if not quiet else None,
    ) as span:
        try:
            yield span
        except Exception as exc:
            if quiet:  # the step around quiet calls lists why its calls failed
                add_failure_reason(_describe(exc)[:300])
            raise


def record_llm_response(
    span: Span,
    *,
    output: Any,
    usage: Mapping[str, int] | None = None,
    messages: Sequence[Any] | None = None,
    tool_calls: Sequence[Any] | None = None,
    finish_reason: str | None = None,
    model: str = "",
) -> None:
    """Response text, the tool calls it asked for, why the model stopped (llm.finish_reason, e.g. "stop" or
    "length") and token counts; with no usage but the prompt messages given, counts are estimated. A reply that only
    calls tools has no text, so its output is the calls. The counts are also added to the open token totals (e.g.
    the query's), together with `model` — the model that actually answered, which is what the totals are later
    asked for. Inside quiet_llm_spans() only the counts and the finish reason are recorded."""
    text = message_text(output)
    calls = to_openinference_tool_calls(tool_calls or [])
    completion = text or (json.dumps(calls, default=str) if calls else "")
    estimated = usage is None and messages is not None
    counts = dict(usage) if usage else (estimate_token_usage(messages, completion) if estimated else None)
    add_token_usage(counts, estimated=estimated, model=model)

    set_attributes(span, {SpanAttributes.LLM_FINISH_REASON: finish_reason or None})
    if counts:
        set_attributes(span, {**get_llm_token_count_attributes(counts), Attr.TOKENS_ESTIMATED: estimated})
    if _quiet.get():
        return
    view = _output_view.get()
    if view is not None and text:
        try:
            text = view(text)
        except Exception:  # tracing must never fail the work it describes: keep the model's own text
            pass
    record_output(span, text or ({"tool_calls": calls} if calls else text))
    reply = content_value({"role": "assistant", "content": text, **({"tool_calls": calls} if calls else {})})
    if reply is not None:
        set_attributes(span, get_llm_attributes(output_messages=[reply]))


def _llm_tools(definitions: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]] | None:
    """Tool definitions in the OpenAI tool format as OpenInference tools (llm.tools.N.tool.json_schema / name /
    description)."""
    tools = [
        {
            "json_schema": dict(definition),
            "name": (definition.get("function") or {}).get("name"),
            "description": (definition.get("function") or {}).get("description"),
        }
        for definition in definitions or ()
        if isinstance(definition, Mapping)
    ]
    return tools or None


def _content(message: Any) -> Any:
    return message.get("content") if isinstance(message, Mapping) else getattr(message, "content", "")


def _role(message: Any) -> str:
    """OpenInference role of a LangChain message or a {"role", "content"} dict."""
    if isinstance(message, Mapping):
        return str(message.get("role", "user"))
    return _ROLE_BY_TYPE.get(getattr(message, "type", ""), "user")


def _task_text(messages: Sequence[Any]) -> str | None:
    """What the call works on, as the LLM span's input.value (Arize AX evals read it as the question): the first user
    message. Later user messages are follow-up instructions (a forced summary, a regenerate request) and the last
    message of an agent step is a tool result. Without a user message, the last message; None without messages."""
    if not messages:
        return None
    task = next((message for message in messages if _role(message) == "user"), messages[-1])
    return message_text(_content(task))


@lru_cache(maxsize=1)
def _tiktoken_encoder() -> Any:
    # tiktoken downloads its vocabulary on first use; without network access that would block, hence opt-in.
    if not get_config().tiktoken_estimates:
        return None
    try:
        import tiktoken

        return tiktoken.get_encoding("o200k_base")
    except Exception:
        return None


def _count_tokens(text: str) -> int:
    encoder = _tiktoken_encoder()
    if encoder is not None:
        try:
            return len(encoder.encode(text, disallowed_special=()))
        except Exception:
            pass
    return max(1, len(text) // 4) if text else 0
