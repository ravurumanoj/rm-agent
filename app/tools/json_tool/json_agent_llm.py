"""Talking to any LLM, and measuring what a run cost.

Part 3 of the agent core.  Everything in this file sits between the loop in
``json_agent_core.py`` and the model: **no LLM library is imported here**.
The caller passes an LLM object in and we call it through its own methods, so
the caller's installation is the only one needed, and no version of ours can
conflict with theirs.

What is inside:

1.  Run measurements   - the token, call and timing models that end up in
    ``result.usage`` and ``result.debug``.
2.  LLM adapters       - one small interface in front of a LangChain chat
    model, an OpenAI-compatible client, an Anthropic client, your own
    function, or any text-only LLM.  ``detect_adapter`` picks one by looking
    at which methods the object has.
3.  Message shapes     - ``to_anthropic`` / ``to_langchain`` and their
    counterparts, so writing your own LLM function is only the call.
4.  ``RateLimiter``    - requests, tokens and concurrent calls per minute,
    shared by every agent of a service.
5.  ``Verbose``        - prints what the agent is doing.

Messages and tool definitions are kept as plain dicts in the OpenAI chat
format throughout, because it is the format the other two can be converted
to most cheaply.  That way the loop itself never knows which LLM it has.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from pydantic import BaseModel, Field

try:  # as a package: json_agent_module.json_agent_llm
    from .json_agent_data import ToolResult, compact_json
except ImportError:  # the core files dropped into a folder of their own
    from json_agent_data import ToolResult, compact_json  # type: ignore[no-redef]

__all__ = [
    "LlmError",
    "LlmAdapter",
    "LlmReply",
    "ToolCallRequest",
    "LangChainAdapter",
    "OpenAIClientAdapter",
    "AnthropicClientAdapter",
    "TextLlmAdapter",
    "CallableAdapter",
    "to_reply",
    "detect_adapter",
    "verify_llm",
    "to_anthropic",
    "from_anthropic",
    "to_langchain",
    "from_langchain",
    "classify_llm_error",
    "extract_json_object",
    "RateLimiter",
    "Verbose",
    "Usage",
    "TokenCounts",
    "TokenBreakdown",
    "ToolUsage",
    "ToolCallCounts",
    "LlmCallCounts",
    "ParallelInfo",
    "ContextInfo",
    "PerCall",
    "DebugInfo",
    "DebugErrorEntry",
    "PhaseEntry",
    "StepEntry",
]


# ---------------------------------------------------------------------------
# 1. What a run measures
# ---------------------------------------------------------------------------


class TokenCounts(BaseModel):
    """Token totals exactly as the provider reported them.

    Nothing here is estimated.  The estimated split is in
    :class:`TokenBreakdown`.
    """

    prompt: int = 0
    completion: int = 0
    total: int = 0
    reasoning: int = 0
    cached_prompt: int = 0


class TokenBreakdown(BaseModel):
    """Where the prompt tokens went, estimated with a tokenizer.

    Providers only report one total per call, so this split is an estimate.
    ``method`` says how it was measured.
    """

    system_prompt: int = 0
    tool_definitions: int = 0
    schema_context: int = 0
    user_query: int = 0
    tool_results: int = 0
    assistant_messages: int = 0
    compaction_summaries: int = 0
    method: str = "estimated"


class ToolUsage(BaseModel):
    """How often one tool ran, how often it failed, and how long it took."""

    calls: int = 0
    errors: int = 0
    ms: float = 0.0


class ToolCallCounts(BaseModel):
    """Calls of the data tools - the ones Python runs - over the whole run.

    No LLM is involved in running them, so they never count as LLM calls and
    use no tokens.  ``next_step`` / ``final_answer`` are the model's own
    decisions written as tool calls: nothing runs for them, so they are
    counted apart, in ``control``.
    """

    total: int = 0
    succeeded: int = 0
    failed: int = 0
    blocked_repeats: int = 0
    duplicates: int = 0
    rejected_by_phase: int = 0
    control: int = 0
    by_tool: dict[str, ToolUsage] = Field(default_factory=dict)


class LlmCallCounts(BaseModel):
    """LLM calls by purpose, so the cost of each part of the run is visible."""

    total: int = 0
    agent: int = 0
    final: int = 0
    compaction: int = 0
    sub_agents: int = 0
    consolidate: int = 0


class ParallelInfo(BaseModel):
    """How much the run used parallel tool calls."""

    turns_with_parallel_calls: int = 0
    max_calls_in_one_turn: int = 0


class ContextInfo(BaseModel):
    """Context size over the run, and what compaction did to it."""

    peak_tokens: int = 0
    compactions: int = 0
    tokens_before_after: list[list[int]] = Field(default_factory=list)


class PerCall(BaseModel):
    """One LLM call: what it was for, its size and how long it took.

    ``tool_calls`` is how many tool calls the model asked for in that reply;
    they run afterwards, in Python, and are not LLM calls.  A sub-agent's
    calls are listed too, with ``purpose`` "task-<id>: <purpose>".
    """

    n: int
    purpose: str
    prompt: int = 0
    completion: int = 0
    ms: float = 0.0
    tool_calls: int = 0
    cached_prompt: int = 0


class Usage(BaseModel):
    """Everything measurable about the run: tokens, calls, timings and cost."""

    iterations: int = 0
    llm_calls: LlmCallCounts = Field(default_factory=LlmCallCounts)
    tool_calls: ToolCallCounts = Field(default_factory=ToolCallCounts)
    parallel: ParallelInfo = Field(default_factory=ParallelInfo)
    tokens: TokenCounts = Field(default_factory=TokenCounts)
    token_breakdown: TokenBreakdown = Field(default_factory=TokenBreakdown)
    context: ContextInfo = Field(default_factory=ContextInfo)
    timing_ms: dict[str, float] = Field(default_factory=dict)
    per_call: list[PerCall] = Field(default_factory=list)
    rate_limit_waits: int = 0
    rate_limit_wait_seconds: float = 0.0
    cost: float | None = None


class DebugErrorEntry(BaseModel):
    """One error, kept in ``result.debug.errors`` for debugging."""

    iteration: int
    type: str
    tool: str | None = None
    args: Any = None
    code: str | None = None
    message: str = ""
    hint: str | None = None
    repeat_count: int = 1
    details: dict | None = None


class PhaseEntry(BaseModel):
    """One phase the run went through, and who chose it."""

    phase: str
    chosen_by: Literal["start", "llm", "limit", "python"] = "llm"
    thought: str | None = None
    llm_calls: int = 0


class StepEntry(BaseModel):
    """One turn of the loop, for ``verbose`` and for debugging."""

    iteration: int
    phase: str
    llm_note: str | None = None
    tool_calls: list[dict] = Field(default_factory=list)


class DebugInfo(BaseModel):
    """Everything needed to see what happened, without re-running the question."""

    errors: list[DebugErrorEntry] = Field(default_factory=list)
    warnings: list[dict] = Field(default_factory=list)
    steps: list[StepEntry] = Field(default_factory=list)
    llm: dict = Field(default_factory=dict)
    phases: list[PhaseEntry] = Field(default_factory=list)
    overrides: list[dict] = Field(default_factory=list)
    missing_next_step: int = 0
    answer_format: str = "final_answer"
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    datasets: list[dict] = Field(default_factory=list)
    plan: list[dict] | None = None
    tasks: list[dict] | None = None
    now_utc: str | None = None  # the date and time every LLM call of the run was told




# ---------------------------------------------------------------------------
# 2. LLM adapters.  No LLM library is imported here: each adapter calls the
# object the caller passed in, through the methods that object already has.
# ---------------------------------------------------------------------------


class LlmError(Exception):
    """The LLM call failed.

    ``temporary`` is ``True`` for 429 / 5xx / timeouts, which are retried with
    backoff; everything else stops the run at once.
    """

    def __init__(self, message: str, temporary: bool = False, status: int | None = None, retry_after: float | None = None):
        super().__init__(message)
        self.message = message
        self.temporary = temporary
        self.status = status
        self.retry_after = retry_after


@dataclass
class ToolCallRequest:
    """One tool call the LLM asked for."""

    id: str
    name: str
    arguments: dict
    broken: str | None = None  # set when the arguments were not valid JSON


@dataclass
class LlmReply:
    """What we read back from any LLM, in one shape.

    Carries the text, the tool calls, the token usage and the finish reason,
    whichever adapter produced it.
    """

    text: str = ""
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    finish_reason: str | None = None
    rate_limit: dict | None = None


_TEMPORARY_SIGNS = (
    "rate limit", "429", "timeout", "timed out", "temporarily", "overloaded",
    "503", "502", "500", "connection", "unavailable", "try again",
)
_PERMANENT_SIGNS = (
    "401", "403", "invalid api key", "authentication", "not found", "404",
    "content filter", "content_filter", "context length", "maximum context",
    "400", "invalid request",
)


def classify_llm_error(exc: Exception) -> LlmError:
    """Decide whether an LLM error is worth retrying.

    The status code is used when the exception has one; otherwise the message
    is matched against the usual words.  Anything unknown counts as permanent,
    so a run never loops on an error it cannot fix.
    """
    status = getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    retry_after = None
    response = getattr(exc, "response", None)
    if response is not None:
        headers = getattr(response, "headers", None) or {}
        try:
            retry_after = float(headers.get("retry-after") or headers.get("Retry-After"))
        except (TypeError, ValueError):
            retry_after = None
        status = status or getattr(response, "status_code", None)

    text = f"{type(exc).__name__}: {exc}".lower()
    if isinstance(status, int):
        temporary = status == 429 or status >= 500
    elif any(sign in text for sign in _PERMANENT_SIGNS):
        temporary = False
    else:
        temporary = any(sign in text for sign in _TEMPORARY_SIGNS)
    return LlmError(f"{type(exc).__name__}: {exc}", temporary=temporary, status=status if isinstance(status, int) else None, retry_after=retry_after)


class LlmAdapter:
    """What every adapter must provide: one call, sync and async."""

    kind = "unknown"
    model_name: str | None = None
    supports_tools = True

    def complete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        raise NotImplementedError

    async def acomplete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        """Default async path: run the sync call in a thread.

        Overridden by any adapter whose LLM has a real async method.
        """
        return await asyncio.to_thread(self.complete, messages, tools, tool_choice, response_format)


def _as_dict(value: Any) -> dict:
    """Read a pydantic model, a dataclass-like object or a dict as a dict."""
    if isinstance(value, dict):
        return value
    for attribute in ("model_dump", "dict", "to_dict"):
        method = getattr(value, attribute, None)
        if callable(method):
            try:
                return method()
            except Exception:  # pragma: no cover - defensive
                pass
    return {key: getattr(value, key) for key in dir(value) if not key.startswith("_") and not callable(getattr(value, key))}


def _parse_arguments(raw: Any) -> tuple[dict, str | None]:
    """Turn the arguments of a tool call into a dict.

    A model sometimes sends text that is not valid JSON.  That is a format
    error the LLM can fix, so it is reported back instead of raising.
    """
    if isinstance(raw, dict):
        return raw, None
    if raw is None or raw == "":
        return {}, None
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        return {}, f"arguments are not valid JSON ({exc}); send a JSON object"
    if not isinstance(parsed, dict):
        return {}, f"arguments must be a JSON object, got {type(parsed).__name__}"
    return parsed, None


def extract_json_object(text: str) -> dict | None:
    """Find the JSON object in a reply, with or without code fences.

    Used by the text-only adapter and by the map / reduce calls of compaction,
    which both ask the model for JSON and must survive a model that wraps it
    in prose.
    """
    if not text:
        return None
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.+?)```", cleaned, re.S)
    if fenced:
        cleaned = fenced.group(1).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


class LangChainAdapter(LlmAdapter):
    """Any LangChain chat model that supports tool calling.

    Recognised by having ``bind_tools`` and ``invoke``.

    LangChain itself is never imported.  The model is used through
    ``bind_tools`` and ``invoke`` / ``ainvoke``, and it converts our plain
    OpenAI-style message dicts on its own, so we do not have to.
    """

    kind = "langchain"

    def __init__(self, llm: Any, model: str | None = None):
        self.llm = llm
        self.model_name = model or getattr(llm, "model_name", None) or getattr(llm, "model", None)

    def _bind(self, tools: list[dict], tool_choice: Any, response_format: Any = None) -> Any:
        model = self.llm
        if response_format is not None:
            try:
                model = model.bind(response_format=response_format)
            except Exception:
                # The provider does not know this option; the prompt asks for
                # JSON anyway and the reply is parsed defensively.
                pass
        if not tools:
            return model
        if tool_choice is not None:
            try:
                return model.bind_tools(tools, tool_choice=tool_choice)
            except Exception:
                # Not every provider supports tool_choice; carry on without it.
                pass
        return model.bind_tools(tools)

    def complete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        try:
            reply = self._bind(tools, tool_choice, response_format).invoke(messages)
        except NotImplementedError as exc:  # bind_tools exists but does nothing
            raise LlmError(f"this model does not support tool calling: {exc}") from exc
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return self._read(reply)

    async def acomplete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        if not hasattr(self.llm, "ainvoke"):
            return await super().acomplete(messages, tools, tool_choice, response_format)
        try:
            reply = await self._bind(tools, tool_choice, response_format).ainvoke(messages)
        except NotImplementedError as exc:
            raise LlmError(f"this model does not support tool calling: {exc}") from exc
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return self._read(reply)

    def _read(self, reply: Any) -> LlmReply:
        """Read text, tool calls and token usage out of a LangChain reply."""
        content = getattr(reply, "content", "")
        if isinstance(content, list):  # some providers return a list of blocks
            content = "".join(
                block.get("text", "") if isinstance(block, dict) else str(block) for block in content
            )
        calls = []
        for index, call in enumerate(getattr(reply, "tool_calls", None) or []):
            call = _as_dict(call)
            arguments, broken = _parse_arguments(call.get("args", call.get("arguments")))
            calls.append(
                ToolCallRequest(
                    id=str(call.get("id") or f"call_{index}"),
                    name=str(call.get("name", "")),
                    arguments=arguments,
                    broken=broken,
                )
            )
        usage = _as_dict(getattr(reply, "usage_metadata", None) or {})
        details = usage.get("input_token_details") or {}
        output_details = usage.get("output_token_details") or {}
        metadata = getattr(reply, "response_metadata", None) or {}
        return LlmReply(
            text=content or "",
            tool_calls=calls,
            prompt_tokens=int(usage.get("input_tokens") or 0),
            completion_tokens=int(usage.get("output_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
            reasoning_tokens=int((output_details or {}).get("reasoning") or 0),
            cached_tokens=int((details or {}).get("cache_read") or 0),
            finish_reason=metadata.get("finish_reason"),
        )


class OpenAIClientAdapter(LlmAdapter):
    """An OpenAI-compatible client, including Azure.

    Recognised by having ``chat.completions.create``, which is the only
    method used, so any library offering it works.

    When the client exposes ``with_raw_response`` the rate-limit headers are
    read from each response and fed to the limiter, which then slows down
    before the provider starts refusing calls rather than after.
    """

    kind = "openai_client"

    def __init__(self, client: Any, model: str | None):
        if not model:
            raise ValueError(
                "an OpenAI-style client needs the deployment / model name, e.g. "
                "create_json_agent(llm=client, data=..., model='gpt-5.4-mini')"
            )
        self.client = client
        self.model_name = model
        self.is_async = type(client).__name__.lower().startswith("async")

    def _payload(self, messages: list[dict], tools: list[dict], tool_choice: Any, response_format: Any = None) -> dict:
        payload: dict[str, Any] = {"model": self.model_name, "messages": messages}
        if tools:
            payload["tools"] = tools
            if tool_choice is not None:
                payload["tool_choice"] = tool_choice
        if response_format is not None:
            payload["response_format"] = response_format
        return payload

    def complete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        if self.is_async:
            raise LlmError("an async client was used on the sync path; call arun() instead")
        try:
            raw, response = self._call_sync(self._payload(messages, tools, tool_choice, response_format))
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return self._read(response, raw)

    def _call_sync(self, payload: dict) -> tuple[Any, Any]:
        """Call the client, reading the rate-limit headers when we can."""
        completions = self.client.chat.completions
        raw_api = getattr(completions, "with_raw_response", None)
        if raw_api is not None:
            try:
                raw = raw_api.create(**payload)
                return raw, raw.parse()
            except TypeError:  # pragma: no cover - older clients
                pass
        return None, completions.create(**payload)

    async def acomplete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        if not self.is_async:
            return await super().acomplete(messages, tools, tool_choice, response_format)
        payload = self._payload(messages, tools, tool_choice, response_format)
        try:
            completions = self.client.chat.completions
            raw_api = getattr(completions, "with_raw_response", None)
            if raw_api is not None:
                raw = await raw_api.create(**payload)
                return self._read(raw.parse(), raw)
            return self._read(await completions.create(**payload), None)
        except Exception as exc:
            raise classify_llm_error(exc) from exc

    def _read(self, response: Any, raw: Any) -> LlmReply:
        choice = response.choices[0]
        message = choice.message
        calls = []
        for index, call in enumerate(getattr(message, "tool_calls", None) or []):
            function = getattr(call, "function", None)
            arguments, broken = _parse_arguments(getattr(function, "arguments", None))
            calls.append(
                ToolCallRequest(
                    id=str(getattr(call, "id", None) or f"call_{index}"),
                    name=str(getattr(function, "name", "")),
                    arguments=arguments,
                    broken=broken,
                )
            )
        usage = getattr(response, "usage", None)
        prompt_details = getattr(usage, "prompt_tokens_details", None) if usage else None
        completion_details = getattr(usage, "completion_tokens_details", None) if usage else None
        headers = {}
        if raw is not None:
            try:
                raw_headers = raw.headers
                headers = {
                    "remaining_requests": _as_int(raw_headers.get("x-ratelimit-remaining-requests")),
                    "remaining_tokens": _as_int(raw_headers.get("x-ratelimit-remaining-tokens")),
                }
            except Exception:  # pragma: no cover - header shape differs per provider
                headers = {}
        return LlmReply(
            text=getattr(message, "content", None) or "",
            tool_calls=calls,
            prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            total_tokens=int(getattr(usage, "total_tokens", 0) or 0),
            reasoning_tokens=int(getattr(completion_details, "reasoning_tokens", 0) or 0),
            cached_tokens=int(getattr(prompt_details, "cached_tokens", 0) or 0),
            finish_reason=getattr(choice, "finish_reason", None),
            rate_limit=headers or None,
        )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class AnthropicClientAdapter(LlmAdapter):
    """An Anthropic client - ``anthropic.Anthropic`` or ``AsyncAnthropic``,
    direct or through a gateway - or anything with the same ``messages.create``.

    The messages and tools are converted with :func:`to_anthropic` and the
    reply is read back with :func:`from_anthropic`, so the SDK is never
    imported; the caller's client, auth, base URL and headers are used as
    they are.  The API requires ``max_tokens``: the agent and the service set it
    from ``JsonAgentConfig.max_output_tokens``; an adapter you build yourself
    keeps its own::

        llm = AnthropicClientAdapter(client, "claude-sonnet-4-6", max_tokens=16000)
    """

    kind = "anthropic_client"

    def __init__(self, client: Any, model: str | None, max_tokens: int = 30_000):
        if not model:
            raise ValueError(
                "an Anthropic client needs the model name, e.g. "
                "JsonAgentService(llm=client, model='claude-sonnet-4-6')"
            )
        self.client = client
        self.model_name = model
        self.max_tokens = max_tokens
        self.is_async = type(client).__name__.lower().startswith("async")

    def _payload(self, messages: list[dict], tools: list[dict], tool_choice: Any) -> dict:
        # response_format has no Anthropic counterpart: the compaction prompts
        # that use it also ask for JSON in words, and the reply is parsed leniently.
        payload = to_anthropic(messages, tools, tool_choice)
        payload["model"] = self.model_name
        payload["max_tokens"] = self.max_tokens
        if hasattr(self.client, "_calculate_nonstreaming_timeout") and getattr(self.client, "timeout", None) is not None:
            # The Anthropic SDK refuses a non-streaming call whose max_tokens
            # might take over 10 minutes (about 21k tokens and up) unless a
            # timeout is given - even though the model stops when it is done.
            # Passing the client's own timeout changes nothing else.
            payload["timeout"] = self.client.timeout
        return payload

    def complete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        if self.is_async:
            raise LlmError("an async client was used on the sync path; call arun() instead")
        try:
            response = self.client.messages.create(**self._payload(messages, tools, tool_choice))
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return to_reply(from_anthropic(response))

    async def acomplete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        if not self.is_async:
            return await super().acomplete(messages, tools, tool_choice, response_format)
        try:
            response = await self.client.messages.create(**self._payload(messages, tools, tool_choice))
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return to_reply(from_anthropic(response))


class TextLlmAdapter(LlmAdapter):
    """Any LLM that only takes text and returns text.

    The fallback when the object has neither ``bind_tools`` nor
    ``chat.completions.create``; a plain ``str -> str`` function qualifies.

    Since such a model cannot call tools, the tools are described in the
    prompt (block B8) and it answers with JSON instead.  A reply that is not
    valid JSON is treated as a format error the model can fix on the next
    turn, never as an LLM failure that ends the run.
    """

    kind = "text_llm"
    supports_tools = False

    def __init__(self, llm: Any, model: str | None = None):
        self.llm = llm
        self.model_name = model or getattr(llm, "model_name", None) or getattr(llm, "model", None) or type(llm).__name__

    def _invoke(self, prompt: str) -> str:
        for attribute in ("invoke", "predict", "complete", "generate"):
            method = getattr(self.llm, attribute, None)
            if callable(method):
                reply = method(prompt)
                return reply if isinstance(reply, str) else str(getattr(reply, "content", reply))
        if callable(self.llm):
            reply = self.llm(prompt)
            return reply if isinstance(reply, str) else str(getattr(reply, "content", reply))
        raise LlmError(f"cannot call an object of type {type(self.llm).__name__}")

    def complete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        prompt = self.flatten(messages, tool_choice)
        try:
            text = self._invoke(prompt)
        except LlmError:
            raise
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return self.parse(text)

    async def acomplete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        ainvoke = getattr(self.llm, "ainvoke", None)
        if not callable(ainvoke):
            return await super().acomplete(messages, tools, tool_choice, response_format)
        prompt = self.flatten(messages, tool_choice)
        try:
            reply = await ainvoke(prompt)
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return self.parse(reply if isinstance(reply, str) else str(getattr(reply, "content", reply)))

    @staticmethod
    def flatten(messages: list[dict], tool_choice: Any = None) -> str:
        """Turn the chat messages into one text prompt."""
        parts = []
        for message in messages:
            role = message.get("role")
            if role == "tool":
                parts.append(f"TOOL RESULT ({message.get('name', 'tool')}): {message.get('content')}")
            elif role == "assistant":
                calls = message.get("tool_calls") or []
                if calls:
                    rendered = [
                        {"name": call["function"]["name"], "arguments": call["function"]["arguments"]}
                        for call in calls
                    ]
                    parts.append("ASSISTANT: " + compact_json({"tool_calls": rendered}))
                else:
                    parts.append(f"ASSISTANT: {message.get('content', '')}")
            elif role == "system":
                parts.append(str(message.get("content", "")))
            else:
                parts.append(f"USER: {message.get('content', '')}")
        if tool_choice:
            parts.append("You must answer now with the final_answer form of the JSON reply.")
        return "\n\n".join(parts)

    @staticmethod
    def parse(text: str) -> LlmReply:
        """Read the JSON reply of a text-only LLM."""
        payload = extract_json_object(text)
        if payload is None:
            return LlmReply(text=text)

        calls: list[ToolCallRequest] = []
        for index, call in enumerate(payload.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            arguments = call.get("arguments", call.get("args", {}))
            if isinstance(arguments, str):
                arguments, broken = _parse_arguments(arguments)
            else:
                broken = None if isinstance(arguments, dict) else "arguments must be a JSON object"
                arguments = arguments if isinstance(arguments, dict) else {}
            calls.append(
                ToolCallRequest(id=f"call_{index}", name=str(call.get("name", "")), arguments=arguments, broken=broken)
            )
        if payload.get("final_answer"):
            calls.append(
                ToolCallRequest(id=f"call_{len(calls)}", name="final_answer", arguments=payload["final_answer"])
            )
        elif payload.get("next_phase"):
            calls.append(
                ToolCallRequest(
                    id=f"call_{len(calls)}",
                    name="next_step",
                    arguments={
                        "thought": str(payload.get("thought", ""))[:300] or "(no thought given)",
                        "next_phase": payload["next_phase"],
                        **({"plan": payload["plan"]} if payload.get("plan") else {}),
                        **({"keep": payload["keep"]} if payload.get("keep") else {}),
                    },
                )
            )
        return LlmReply(text=str(payload.get("thought", "")) if calls else text, tool_calls=calls)


def to_reply(value: Any) -> LlmReply:
    """Turn what a caller's own function returned into an ``LlmReply``.

    A plain dict is enough, so the caller never has to import anything from
    this package::

        {"text": ..., "tool_calls": [...], "usage": {...}}

    Both the OpenAI names (``prompt_tokens``) and the Anthropic ones
    (``input_tokens``) are read, since the caller reports whichever their own
    client gives them.
    """
    if isinstance(value, LlmReply):
        return value
    if not isinstance(value, Mapping):
        return LlmReply(text=str(value))

    calls: list[ToolCallRequest] = []
    for index, call in enumerate(value.get("tool_calls") or []):
        call = _as_dict(call)
        arguments, broken = _parse_arguments(call.get("arguments", call.get("args")))
        calls.append(
            ToolCallRequest(
                id=str(call.get("id") or f"call_{index}"),
                name=str(call.get("name", "")),
                arguments=arguments,
                broken=broken,
            )
        )

    usage = value.get("usage") or {}
    prompt = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    completion = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    return LlmReply(
        text=str(value.get("text") or ""),
        tool_calls=calls,
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=int(usage.get("total_tokens") or 0) or prompt + completion,
        reasoning_tokens=int(usage.get("reasoning_tokens") or 0),
        cached_tokens=int(usage.get("cached_tokens") or usage.get("cache_read_input_tokens") or 0),
        finish_reason=value.get("finish_reason"),
    )


class CallableAdapter(LlmAdapter):
    """An LLM the caller drives themselves.

    This is the way to use a model we have no adapter for -- Anthropic,
    Bedrock, Gemini, a company gateway.  The caller writes one function::

        def my_llm(messages, tools, tool_choice=None, response_format=None) -> dict

    and returns a plain dict (see ``to_reply``).  ``messages`` and ``tools``
    arrive in the OpenAI chat format, which every provider documents a
    conversion for, and the caller's own client, auth and retries are used
    throughout.  Nothing from this package needs importing, so their code
    never depends on a version of ours.

    An ``async def`` function is awaited; a normal one runs in a thread.
    """

    kind = "callable"

    def __init__(self, fn: Any, model: str | None = None):
        self.fn = fn
        self.model_name = model or getattr(fn, "model_name", None) or getattr(fn, "__name__", "callable")

    def complete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        try:
            reply = self.fn(messages, tools, tool_choice=tool_choice, response_format=response_format)
        except LlmError:
            raise
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return to_reply(reply)

    async def acomplete(
        self, messages: list[dict], tools: list[dict], tool_choice: Any = None, response_format: Any = None
    ) -> LlmReply:
        if not inspect.iscoroutinefunction(self.fn):
            return await super().acomplete(messages, tools, tool_choice, response_format)
        try:
            reply = await self.fn(messages, tools, tool_choice=tool_choice, response_format=response_format)
        except LlmError:
            raise
        except Exception as exc:
            raise classify_llm_error(exc) from exc
        return to_reply(reply)


def _takes_messages(fn: Any) -> bool:
    """Tell a caller's chat function from a text-only LLM.

    The first takes ``(messages, tools, ...)``, the second one string, so the
    number of parameters is enough to tell them apart.
    """
    try:
        return len(inspect.signature(fn).parameters) >= 2
    except (TypeError, ValueError):  # a builtin or a C function has no signature
        return False


_NO_ADAPTER = """cannot tell how to call an LLM of type {kind}.

Pass one of:
  * your own function - works with any SDK, and the way to use one we do not
    recognise (Bedrock, Gemini, a company gateway):

        def my_llm(messages, tools, tool_choice=None, response_format=None) -> dict:
            ...                       # your client, your auth, your retries
            return {{"text": ..., "tool_calls": [...], "usage": {{...}}}}

  * a LangChain chat model      (has bind_tools + invoke)
  * an OpenAI-compatible client (has chat.completions.create), with model=...
  * an Anthropic client         (has messages.create), with model=...
  * a text-only model: anything callable with one string, or with an invoke /
    predict / complete / generate method.  To drive one that has none of
    those, wrap it yourself: TextLlmAdapter(llm)

See the "Bringing your own LLM" section of the README."""

_TEXT_METHODS = ("invoke", "predict", "complete", "generate")


def detect_adapter(llm: Any, model: str | None = None, max_output_tokens: int | None = None) -> LlmAdapter:
    """Work out what kind of LLM object was passed in.

    The order is an adapter the caller built, their own function, a LangChain
    chat model, an OpenAI-compatible client, an Anthropic client, then a
    text-only model.  Nothing is imported: we only look at what the object is
    and which methods it has.

    An object matching none of them raises here.  It used to be driven as a
    text-only model, which failed several calls later with a message about the
    wrong thing; a raw Bedrock client lands exactly there.
    """
    if isinstance(llm, LlmAdapter):
        return llm
    if callable(llm) and not hasattr(llm, "bind_tools") and _takes_messages(llm):
        return CallableAdapter(llm, model)
    if hasattr(llm, "bind_tools") and (hasattr(llm, "invoke") or hasattr(llm, "ainvoke")):
        return LangChainAdapter(llm, model)
    chat = getattr(llm, "chat", None)
    if chat is not None and hasattr(getattr(chat, "completions", None), "create"):
        return OpenAIClientAdapter(llm, model)
    if callable(getattr(getattr(llm, "messages", None), "create", None)):
        if max_output_tokens:
            return AnthropicClientAdapter(llm, model, max_tokens=max_output_tokens)
        return AnthropicClientAdapter(llm, model)
    # A text-only model is recognised, not guessed: it is either callable with
    # one argument or has a method that takes a prompt.
    if callable(llm) or any(callable(getattr(llm, name, None)) for name in _TEXT_METHODS):
        return TextLlmAdapter(llm, model)
    raise LlmError(_NO_ADAPTER.format(kind=type(llm).__name__))


_VERIFY_TOOL = {
    "type": "function",
    "function": {
        "name": "report",
        "description": "Report the word you were asked to report.",
        "parameters": {
            "type": "object",
            "properties": {"word": {"type": "string", "description": "The word from the instructions."}},
            "required": ["word"],
            "additionalProperties": False,
        },
    },
}


def verify_llm(llm: Any, model: str | None = None) -> list[str]:
    """Check an LLM integration with one call, before running a real question.

    Makes the model call a tool with a word that appears only in the system
    prompt.  That single round trip exercises everything the agent depends on:
    the prompt arriving, the tool definitions arriving, ``tool_choice`` being
    honoured, the tool call coming back readable, and usage being reported.

    Returns the problems found, empty when the integration is sound::

        for problem in verify_llm(my_llm):
            print(problem)

    Each problem is a sentence a caller can act on, not a stack trace.
    """
    adapter = detect_adapter(llm, model)
    messages = [
        {"role": "system", "content": "You report words. The word to report is 'banana'."},
        {"role": "user", "content": "Report the word."},
    ]
    choice = {"type": "function", "function": {"name": "report"}}

    # An async function has to be awaited, or the check reads a coroutine as
    # the answer and reports problems that are not there.  verify_llm itself
    # stays synchronous, so it can be run from a script; call it outside a
    # running event loop.
    is_async = inspect.iscoroutinefunction(getattr(adapter, "fn", None))
    try:
        reply = (
            asyncio.run(adapter.acomplete(messages, [_VERIFY_TOOL], tool_choice=choice))
            if is_async
            else adapter.complete(messages, [_VERIFY_TOOL], tool_choice=choice)
        )
    except Exception as exc:
        return [f"the call itself failed: {type(exc).__name__}: {exc}"]

    problems: list[str] = []
    if not reply.tool_calls:
        problems.append(
            "no tool call came back: the tools or tool_choice are not reaching the model, "
            "or the tool calls in the reply are not being read"
        )
    else:
        call = reply.tool_calls[0]
        if call.name != "report":
            problems.append(f"the model called '{call.name}' instead of 'report'; check the tool definitions")
        if call.broken:
            problems.append(f"the tool arguments could not be read: {call.broken}")
        elif str(call.arguments.get("word", "")).strip().lower() != "banana":
            problems.append(
                "the model did not report the word from the system prompt, so the system prompt is not "
                "reaching it; check the message conversion"
            )
    if not reply.total_tokens:
        problems.append("no token usage was reported, so every cost figure in the result will read zero")
    return problems


# ---------------------------------------------------------------------------
# 3. Message shapes, so a caller's own function is only the call
#
# Writing an LLM function means two jobs: converting our messages and tools
# into the shape the provider wants, and making the call.  The call is the
# caller's -- their client, gateway, auth and retries.  The conversion is the
# same for everyone on that provider, so it is here.
#
# Two shapes cover almost everything: the rest of the industry speaks the
# OpenAI format already (vLLM, Ollama, LM Studio, TGI, Azure, most company
# gateways) and needs no conversion at all.  Each function imports only what
# it uses, so no SDK has to be installed for this file to import.
# ---------------------------------------------------------------------------


def to_anthropic(messages: list[dict], tools: list[dict] | None = None, tool_choice: Any = None) -> dict:
    """Our messages and tools -> keyword arguments for ``messages.create``.

    ``model`` and ``max_tokens`` stay yours: only you know your deployment.
    """
    system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")

    chat: list[dict] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            continue

        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id", ""),
                "content": str(message.get("content", "")),
            }
            # Results of calls made in parallel belong in one user turn;
            # splitting them teaches the model to stop calling in parallel.
            _append_turn(chat, "user", [block])

        elif role == "assistant" and message.get("tool_calls"):
            blocks: list[dict] = []
            if message.get("content"):
                blocks.append({"type": "text", "text": message["content"]})
            for call in message["tool_calls"]:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["function"]["name"],
                        "input": json.loads(call["function"]["arguments"] or "{}"),
                    }
                )
            _append_turn(chat, "assistant", blocks)

        elif message.get("content"):
            _append_turn(chat, role, message["content"])

    payload: dict[str, Any] = {"messages": chat}
    if system:
        payload["system"] = system  # Anthropic takes it as its own parameter
    if tools:
        payload["tools"] = [
            {
                "name": tool["function"]["name"],
                "description": tool["function"].get("description", ""),
                "input_schema": tool["function"]["parameters"],
            }
            for tool in tools
        ]
    if tool_choice:
        # Some newer models reject a forced choice; send {"type": "auto"}
        # there instead and let the prompt ask for the tool by name.
        payload["tool_choice"] = {"type": "tool", "name": tool_choice["function"]["name"]}
    return payload


def _append_turn(chat: list[dict], role: str, content: Any) -> None:
    """Add a turn, joining it to the previous one when the role is the same.

    Anthropic expects user and assistant turns to alternate, while the agent
    adds its notes and status line as a user message of their own right after
    the tool results.  Joined, the tool results come first, as required.
    """
    if chat and chat[-1]["role"] == role:
        previous = chat[-1]["content"]
        blocks = previous if isinstance(previous, list) else [{"type": "text", "text": previous}]
        extra = content if isinstance(content, list) else [{"type": "text", "text": content}]
        chat[-1]["content"] = blocks + extra
    else:
        chat.append({"role": role, "content": content})


def from_anthropic(response: Any) -> dict:
    """An Anthropic response -> the reply the agent reads."""
    blocks = getattr(response, "content", None) or []
    usage = getattr(response, "usage", None)
    return {
        "text": "".join(block.text for block in blocks if getattr(block, "type", "") == "text"),
        "tool_calls": [
            {"id": block.id, "name": block.name, "arguments": block.input}
            for block in blocks
            if getattr(block, "type", "") == "tool_use"
        ],
        "usage": {
            "input_tokens": getattr(usage, "input_tokens", 0) or 0,
            "output_tokens": getattr(usage, "output_tokens", 0) or 0,
            "cached_tokens": getattr(usage, "cache_read_input_tokens", 0) or 0,
        },
        "finish_reason": getattr(response, "stop_reason", None),
    }


def to_langchain(messages: list[dict], inline_tool_calls: bool = True) -> list:
    """Our messages -> LangChain message objects.

    Needed by anything that reads ``.type`` and ``.content`` off a message
    instead of accepting dicts: handing those a dict turns every message into
    an empty one without raising, and the run fails as if the prompt were bad.
    """
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

    out = []
    for message in messages:
        role = message.get("role")
        content = message.get("content") or ""

        if role == "system":
            out.append(SystemMessage(content=content))

        elif role == "tool":
            # Name the tool in the text: a wrapper that turns tool results into
            # plain user messages leaves no other clue which call this answers.
            out.append(
                ToolMessage(
                    content=f"[tool_result:{message.get('name', 'tool')}] {content}",
                    tool_call_id=message.get("tool_call_id") or "",
                )
            )

        elif role == "assistant":
            calls = message.get("tool_calls") or []
            # Wrappers that forward only role and content drop the structured
            # calls, and then the model cannot see what it just asked for.
            # Harmless duplication where the proper fields are used.
            if calls and inline_tool_calls:
                rendered = json.dumps(
                    [{"name": c["function"]["name"], "arguments": c["function"]["arguments"]} for c in calls]
                )
                content = f"{content}\n[tool_calls] {rendered}" if content else f"[tool_calls] {rendered}"
            out.append(AIMessage(content=content, additional_kwargs={"tool_calls": calls} if calls else {}))

        else:
            out.append(HumanMessage(content=content))
    return out


def from_langchain(reply: Any) -> dict:
    """A LangChain ``AIMessage`` -> the reply the agent reads."""
    # additional_kwargs first: a wrapper that builds the message by hand
    # usually puts the raw calls there rather than in .tool_calls.
    raw = (getattr(reply, "additional_kwargs", None) or {}).get("tool_calls") or []
    calls = [
        {
            "id": call.get("id") or f"call_{index}",
            "name": call.get("function", {}).get("name", ""),
            "arguments": call.get("function", {}).get("arguments") or "{}",
        }
        for index, call in enumerate(raw)
    ]
    if not calls:
        calls = [
            {"id": call.get("id") or f"call_{index}", "name": call.get("name", ""), "arguments": call.get("args") or {}}
            for index, call in enumerate(getattr(reply, "tool_calls", None) or [])
        ]

    metadata = getattr(reply, "response_metadata", None) or {}
    # usage_metadata is the modern spelling, token_usage the one a hand-built
    # message usually carries; both are understood.
    usage = getattr(reply, "usage_metadata", None) or metadata.get("token_usage") or {}

    content = getattr(reply, "content", "")
    if isinstance(content, list):  # some providers return a list of blocks
        content = "".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)

    return {
        "text": content or "",
        "tool_calls": calls,
        "usage": usage,
        "finish_reason": metadata.get("finish_reason"),
    }


# ---------------------------------------------------------------------------
# 4. Rate limiting
# ---------------------------------------------------------------------------


class RateLimiter:
    """Requests per minute, tokens per minute and calls at the same time.

    One limiter is shared by everything in a service: the main agent, the
    sub-agents and the map-reduce calls, because the quota belongs to the
    deployment, not to one agent.

    The defaults are about 90% of one Azure gpt-5.4-mini quota (197 requests
    and 197,000 tokens per minute); the 10% margin covers estimation error
    and anything else sharing the deployment.  Set them from your own quota.

    Tokens are *reserved* before a call with an estimate and corrected
    afterwards with the real usage, because the provider counts the whole
    prompt, not only what we send new.

    Safe across threads and event loops: ``ask()`` from a thread pool runs
    each question on a loop of its own, and all of them share this limiter.
    Every reservation is handed back with :meth:`settle`, cancelled calls
    included, so a time-out can never use up a slot for good.
    """

    def __init__(self, requests_per_minute: int = 180, tokens_per_minute: int = 180_000, max_concurrent: int = 10):
        self.requests_per_minute = requests_per_minute
        self.tokens_per_minute = tokens_per_minute
        self.max_concurrent = max_concurrent
        self._requests: deque[float] = deque()
        self._tokens: deque[list] = deque()  # [timestamp, tokens, still holds a slot]
        # A plain thread lock, held for bookkeeping only and never across an
        # await - asyncio locks and semaphores belong to one event loop.
        self._guard = threading.Lock()
        self._in_flight = 0
        self._slow_until = 0.0
        self.waits = 0
        self.wait_seconds = 0.0

    def _prune(self, now: float) -> None:
        while self._requests and now - self._requests[0] >= 60:
            self._requests.popleft()
        while self._tokens and now - self._tokens[0][0] >= 60:
            self._tokens.popleft()

    async def reserve(self, estimated_tokens: int) -> list:
        """Wait until there is room, then book one call, one request and its tokens."""
        while True:
            with self._guard:
                now = time.monotonic()
                self._prune(now)
                used = sum(entry[1] for entry in self._tokens)
                room_for_call = self._in_flight < self.max_concurrent
                room_for_requests = len(self._requests) < self.requests_per_minute
                room_for_tokens = used + estimated_tokens <= self.tokens_per_minute or not self._tokens
                in_quota = now >= self._slow_until and room_for_requests and room_for_tokens
                if in_quota and room_for_call:
                    self._in_flight += 1
                    self._requests.append(now)
                    reservation = [now, float(estimated_tokens), True]
                    self._tokens.append(reservation)
                    return reservation
                if in_quota:
                    # Only the cap on calls at the same time is full; one of
                    # them finishes soon.  Not a wait for the quota.
                    wait = 0.05
                else:
                    oldest = min(
                        [entry for entry in (self._requests[0] if self._requests else None, self._tokens[0][0] if self._tokens else None) if entry is not None],
                        default=now,
                    )
                    wait = max(0.05, min(60 - (now - oldest), 5.0), self._slow_until - now)
                    self.waits += 1
                    self.wait_seconds += wait
            await asyncio.sleep(wait)

    def settle(self, reservation: list, actual_tokens: int) -> None:
        """Replace the estimate with what the call really used, and free its slot.

        Calling it twice for one reservation frees the slot only once.
        """
        with self._guard:
            reservation[1] = float(actual_tokens or reservation[1])
            if len(reservation) > 2 and reservation[2]:
                reservation[2] = False
                self._in_flight = max(0, self._in_flight - 1)

    def note_headers(self, headers: Mapping[str, Any] | None) -> None:
        """Slow down early when the provider says little quota is left."""
        if not headers:
            return
        remaining_tokens = headers.get("remaining_tokens")
        remaining_requests = headers.get("remaining_requests")
        with self._guard:
            if isinstance(remaining_tokens, int) and remaining_tokens < self.tokens_per_minute * 0.1:
                self._slow_until = max(self._slow_until, time.monotonic() + 1.0)
            if isinstance(remaining_requests, int) and remaining_requests < max(2, self.requests_per_minute * 0.05):
                self._slow_until = max(self._slow_until, time.monotonic() + 1.0)


# ---------------------------------------------------------------------------
# 5. Verbose output
# ---------------------------------------------------------------------------


class Verbose:
    """Prints what the agent is doing.

    ``False`` prints nothing, ``True`` prints one block per turn, ``2`` also
    prints full tool results and token counts.  Uses ``rich`` when it is
    installed and plain ``print`` when it is not.  Everything also goes to the
    standard ``logging`` module, so a project with its own logger picks it up.
    """

    def __init__(self, level: bool | int = False, name: str = "json_agent"):
        self.level = 0 if level is False else (2 if level == 2 else 1 if level else 0)
        self.name = name
        self._console = None
        if self.level:
            try:
                from rich.console import Console

                self._console = Console()
            except Exception:
                self._console = None
        self.log = logging.getLogger(f"json_agent.{name}")
        # A sub-agent's lines carry its task, so they can be told from the
        # parent's while several run at the same time.
        self.prefix = f"{name} | " if name.startswith("task-") else ""

    def write(self, text: str, style: str | None = None, markup: bool = False) -> None:
        """Print one line, falling back to plain text when rich is missing.

        Text is printed as it is: rich markup is used only for the headers
        written here (``markup=True``).  Before, every line went through it, so
        a label such as ``[llm agent]`` was taken for a style tag and vanished,
        and any ``[...]`` in the data was at risk.
        """
        if self.prefix:
            lead = len(text) - len(text.lstrip("\n"))
            text = text[:lead] + self.prefix + text[lead:]
        self.log.info(text)
        if not self.level:
            return
        if self._console is not None:
            self._console.print(text, style=style, highlight=False, soft_wrap=True, markup=markup, emoji=False)
        else:  # plain terminals may not handle every character
            try:
                print(text)
            except UnicodeEncodeError:  # pragma: no cover - console dependent
                print(text.encode("ascii", "replace").decode("ascii"))

    def question(self, question: str) -> None:
        """The question, once at the start of a run."""
        if self._console is not None and self.level:
            from rich.markup import escape

            self.write(f"[bold]question:[/bold] {escape(question)}", markup=True)
        else:
            self.write(f"question: {question}")

    def turn(self, iteration: int, phase: str, thought: str | None) -> None:
        if not self.level:
            return
        if self._console is not None:
            self.write(f"\n[bold]step {iteration}[/bold] | phase {phase}", markup=True)
        else:
            self.write(f"\nstep {iteration} | phase {phase}")
        if thought:
            self.write(f"  thought: {thought}")

    def tool(self, call: "ToolCallRequest", result: ToolResult, ms: float, parallel: bool) -> None:
        if not self.level:
            return
        arguments_in = call.arguments if isinstance(call.arguments, dict) else {}
        if call.name in ("next_step", "final_answer"):
            # The model's decisions: nothing ran, and the thought is already
            # printed - one short line instead of the arguments twice over.
            if not result.ok:
                self.write(f"  -> {call.name} refused: {result.error.message if result.error else ''}", style="red")
            elif call.name == "next_step":
                plan = arguments_in.get("plan") or []
                tasks = f" ({len(plan)} task(s))" if plan else ""
                self.write(f"  -> next phase: {arguments_in.get('next_phase')}{tasks}")
            else:
                answer = str(arguments_in.get("answer") or "")
                key_values = arguments_in.get("key_values") or []
                self.write(f"  -> final_answer: {len(answer):,} characters, {len(key_values)} key value(s)")
            return
        mark = " (parallel)" if parallel else ""
        status = "ok" if result.ok else f"ERROR {result.error.code if result.error else ''}"
        arguments = compact_json(call.arguments)
        if self.level == 1 and len(arguments) > 160:
            arguments = arguments[:157] + "..."
        style = None if result.ok else "red"
        self.write(f"  -> {call.name}{mark} {arguments}", style=style)
        preview = compact_json(result.for_llm().get("data")) if result.ok else (result.error.message if result.error else "")
        if self.level == 1 and len(preview) > 200:
            preview = preview[:197] + "..."
        self.write(f"     {status} [{result.result_id}] {preview} ({ms:.0f} ms)", style=style)

    def call(self, purpose: str, reply: "LlmReply", took_ms: float, number: int | None = None) -> None:
        """At level 2, print what one LLM call cost and what it said.

        ``number`` is the call's place in ``usage.per_call``, so a line here
        can be found in the debug list (a sub-agent counts its own calls).
        """
        if self.level < 2:
            return
        label = f"llm call {number} | {purpose}" if number else f"llm {purpose}"
        self.write(
            f"  [{label}] prompt {reply.prompt_tokens} (cached {reply.cached_tokens})"
            f" + completion {reply.completion_tokens}"
            f"{f' + reasoning {reply.reasoning_tokens}' if reply.reasoning_tokens else ''}"
            f" | {took_ms:.0f} ms | finish {reply.finish_reason}"
        )
        if reply.text:
            self.write(f"  [llm text] {reply.text.strip()[:500]}")

    def event(self, text: str, style: str = "yellow") -> None:
        if self.level:
            self.write(f"  * {text}", style=style)

    def usage(self, usage: Usage) -> None:
        if not self.level:
            return
        tokens = usage.tokens
        self.write(
            f"\nfinished: steps {usage.iterations} | LLM calls {usage.llm_calls.total} | tool calls run in Python "
            f"{usage.tool_calls.total} (failed {usage.tool_calls.failed}) | tokens prompt {tokens.prompt} + completion "
            f"{tokens.completion} = {tokens.total} (cached {tokens.cached_prompt}) | "
            f"{usage.timing_ms.get('total', 0):.0f} ms"
        )
