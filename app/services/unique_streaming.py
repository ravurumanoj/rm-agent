"""Genuine (token-by-token) streaming of a reply into the Unique chat.

WIRED IN for the final answer (piece 2): FinalAgent asks the LLM router to stream the answer through
`Integrated.chat_stream_completion` when the turn has a chat to stream into and its primary model is served by
Unique (UNIQUE_NATIVE_STREAMING, on by default). Unique renders the [sourceN] markers itself from the
`searchContext` built by `build_search_context`, so the RM never sees a raw marker. Every other case (LLMaaS /
fallback models, a failed native stream) keeps the existing replay `stream_reply` in app/services/unique_chat.py.
See the INTEGRATION NOTES at the bottom of this file.

Three independent pieces:

  1. `stream_live_text(ctx, deltas)`    - relay an async iterator of text deltas into the chat UI, throttled.
                                          Use when *we* hold the token stream (OpenAI-compatible provider). Not wired.
  2. `stream_final_answer(ctx, msgs)`   - hand the final LLM call to Unique and let Unique stream it to the
                                          frontend itself (`Integrated.chat_stream_completion`). Wired in.
  3. `stream_responses_answer(ctx, s)`  - same, via the Responses API (`Integrated.responses_stream`). Not wired.

Pieces 2 and 3 are the only *real* streaming available on the Unique provider: `UniqueAILLM.astream`
(app/services/llm_unique.py) yields a single chunk because `ChatCompletion.create` is a blocking,
non-streaming call, so piece 1 degenerates to one chunk there. Piece 1 is real only against a provider whose
`astream` genuinely yields tokens, i.e. the OpenAI-compatible fallback client.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, AsyncIterator, Callable, Iterable

from app.services.unique_chat import UniqueChatContext
from app.services.unique_sdk_client import configure_unique_sdk
from app.utils.logger import logger

__all__ = [
    "NativeStreamResult",
    "StreamThrottle",
    "build_search_context",
    "can_stream",
    "can_stream_natively",
    "iter_text_deltas",
    "stream_live_text",
    "stream_final_answer",
    "stream_responses_answer",
    "to_unique_messages",
]


@dataclass(frozen=True)
class StreamThrottle:
    """How often the UI is updated while tokens arrive.

    Every push is one HTTP round-trip to Unique, so an unthrottled relay sends hundreds of calls for one answer.
    A chunk is sent only when BOTH thresholds are met: at least `min_chars` new characters have accumulated AND
    at least `min_interval_s` has passed since the last push. The final state is always pushed regardless.
    """

    min_chars: int = 24
    min_interval_s: float = 0.25


def can_stream(ctx: UniqueChatContext) -> bool:
    """True when this turn has a placeholder assistant message to stream into.

    Only `unique.chat.external-module.chosen` carries `payload.assistantMessage.id`. On
    `unique.chat.user-message.created` there is no message to stream into, so every function here must be skipped
    and the turn has to fall back to the normal single write.
    """
    return bool(ctx.message_id and ctx.chat_id)


def can_stream_natively(ctx: UniqueChatContext | None) -> bool:
    """True when Unique itself can stream the answer into this turn's message (`Integrated.chat_stream_completion`).

    That call needs the placeholder message, the RM message that triggered the turn and the assistant: all three
    are required by the SDK (`Integrated.CommonIntegratedParams`).
    """
    return bool(ctx and can_stream(ctx) and ctx.user_message_id and ctx.assistant_id)


@dataclass(frozen=True)
class NativeStreamResult:
    """What Unique returns once it has streamed and saved the answer (`Integrated.StreamCompletionResult`).

    - original_text: the model's text as written, with its [sourceN] markers; what our citation checks read.
    - rendered_text: the text Unique streamed and saved, with the markers it resolved turned into <sup>k</sup>.
    - references: the Message.Reference entries Unique attached for the sources the answer cites.
    - usage: token counts when Unique reports them.
    """

    original_text: str
    rendered_text: str
    references: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    stopped_by_user: bool = False


# An empty, backend-valid entry for a searchContext position no source fills. Unique's own toolkit pads the same way
# (unique_toolkit HistoryManager.get_content_chunks_for_backend: empty key and chunkId).
_PLACEHOLDER_SOURCE: dict[str, Any] = {"id": "", "chunkId": "", "key": ""}


def build_search_context(references: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Our tracked sources as Unique's `searchContext`, positioned so that entry N backs the marker [sourceN].

    Unique resolves [sourceN] to the Nth entry of the list (0-based). ReferenceManager numbers from 1, so position
    0 is a placeholder and position N carries our source N; a number with no source gets a placeholder too. That
    way the evidence, the prompt and the markers the model writes stay exactly as they are.
    """
    by_number: dict[int, dict[str, Any]] = {}
    for ref in references:
        try:
            number = int(ref["source_number"])
        except (KeyError, TypeError, ValueError):
            continue
        if number >= 1:
            by_number[number] = ref
    if not by_number:
        return []
    context = [dict(_PLACEHOLDER_SOURCE) for _ in range(max(by_number) + 1)]
    for number, ref in by_number.items():
        source_id = str(ref.get("content_id") or ref.get("marker") or number)
        title = str(ref.get("title") or source_id)
        entry: dict[str, Any] = {"id": source_id, "chunkId": source_id, "key": title, "title": title}
        if ref.get("uri"):
            entry["url"] = str(ref["uri"])
        if ref.get("snippet"):
            entry["description"] = str(ref["snippet"])
        context[number] = entry
    # DIAGNOSTIC (scenario B - the marker mapping). Our half: which id sits at which position, and the field
    # names of one entry. Read with native_stream_parsed: if the sourceId Unique returns for <sup>1</sup> is the
    # id logged here at position 1, it maps by position; if it is the id at the position one lower, it maps by
    # sequenceNumber (which we do not send) and build_search_context's assumption is wrong.
    logger.info(
        "[UNIQUE] native_stream_context_sent entries=%s position_to_id=%s entry_fields=%s",
        len(context), [(index, str(entry.get("id") or "")) for index, entry in enumerate(context)][:10],
        sorted(context[max(by_number)]),
    )
    return context


def to_unique_messages(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """LangChain messages -> the `[{"role": ..., "content": ...}]` shape the Unique APIs expect.

    Same mapping as `UniqueAILLM._to_unique_messages` (app/services/llm_unique.py:91), duplicated here as a plain
    function so this module stays importable on its own. Already-normalised dicts pass through untouched.
    """
    roles = {"human": "user", "ai": "assistant", "system": "system"}
    normalized: list[dict[str, Any]] = []
    for message in messages:
        if isinstance(message, dict):
            normalized.append({"role": str(message.get("role") or "user"), "content": str(message.get("content") or "")})
            continue
        content = getattr(message, "content", "")
        if isinstance(content, list):
            content = "\n".join(str(item) for item in content)
        normalized.append({"role": roles.get(getattr(message, "type", ""), "user"), "content": str(content or "")})
    return normalized


# --------------------------------------------------------------------------------------------------------------
# 1. Relay a token stream we hold ourselves into the chat UI
# --------------------------------------------------------------------------------------------------------------


async def iter_text_deltas(llm: Any, messages: list[Any], **kwargs: Any) -> AsyncIterator[str]:
    """Adapt any LangChain-style `.astream()` into a stream of plain text deltas.

    Yields only the new text of each chunk, so the caller never has to know about `AIMessageChunk`. Works with the
    router (app/services/llm_router.py:199) and with the OpenAI-compatible fallback client. Remember that on the
    Unique provider this yields exactly one delta holding the whole answer.
    """
    async for chunk in llm.astream(messages, **kwargs):
        content = getattr(chunk, "content", chunk)
        if isinstance(content, list):
            content = "".join(str(item) for item in content)
        if content:
            yield str(content)


async def stream_live_text(
    ctx: UniqueChatContext,
    deltas: AsyncIterator[str],
    *,
    throttle: StreamThrottle | None = None,
    render: Callable[[str], str] | None = None,
) -> str:
    """Push text into the assistant message as it arrives and return the full text once the stream ends.

    `deltas` yields the new text of each token/chunk; this accumulates it and pushes growing snapshots through
    `Message.create_event`, which the Unique docs describe as UI-only ("This only updates the UI, not the
    database") and name as the primitive for custom streaming. So the caller MUST still persist the answer
    afterwards - `write_assistant_message` (app/services/unique_chat.py:56) is unchanged and still does that.

    `render` is an optional hook applied to the accumulated text before each push, for turning `[sourceN]` markers
    into `<sup>k</sup>` live. Without it the RM briefly sees raw `[sourceN]` markers until the final write
    replaces them.

    Error behaviour, deliberately asymmetric:
      - A failed UI push is cosmetic: it is logged once, pushing stops, and the stream is still drained so the
        answer completes. The turn must not die because the typing effect broke.
      - An exception from `deltas` is the answer itself failing, so it propagates to the caller.
    """
    throttle = throttle or StreamThrottle()
    parts: list[str] = []
    pending = 0
    last_push = monotonic()

    # Resolved only when there is somewhere to push, so a turn without a placeholder message (or without the SDK
    # installed) still drains the stream and returns the answer instead of raising.
    pushing = can_stream(ctx)
    sdk = configure_unique_sdk() if pushing else None
    identity = ctx.identity if pushing else {}
    if not pushing:
        logger.info("[UNIQUE] live_stream_skipped chat_id=%s reason=no_placeholder_message", ctx.chat_id)

    async def push(text: str) -> bool:
        """Send one snapshot; returns False once the UI push has failed and should not be retried."""
        try:
            await sdk.Message.create_event_async(
                **identity, messageId=ctx.message_id, chatId=ctx.chat_id, text=render(text) if render else text
            )
            return True
        except Exception:
            logger.warning("[UNIQUE] live_stream_push_failed chat_id=%s; the answer continues", ctx.chat_id,
                           exc_info=True)
            return False

    async for delta in deltas:
        parts.append(delta)
        pending += len(delta)
        if not pushing:
            continue
        now = monotonic()
        if pending >= throttle.min_chars and (now - last_push) >= throttle.min_interval_s:
            pushing = await push("".join(parts))
            pending = 0
            last_push = now

    full_text = "".join(parts)
    # Always land on the complete text, so the UI never stops mid-sentence on a throttled tail.
    if pushing and pending:
        await push(full_text)
    logger.info("[UNIQUE] live_stream_completed chat_id=%s chars=%s", ctx.chat_id, len(full_text))
    return full_text


# --------------------------------------------------------------------------------------------------------------
# 2 + 3. Let Unique run the final call and stream it to the frontend itself
# --------------------------------------------------------------------------------------------------------------


def _resolve_integrated(method_name: str) -> tuple[Any, bool]:
    """Return (callable, is_async) for an `unique_sdk.Integrated` method, preferring an `_async` variant.

    The SDK exposes `_async` twins for most resources (`Message.modify_async` etc.), but the published reference
    only documents the sync `Integrated` names, so this probes for the async one and falls back to running the
    blocking call in a thread - the same approach as `UniqueAILLM.ainvoke` (app/services/llm_unique.py:338).
    """
    integrated = getattr(configure_unique_sdk(), "Integrated", None)
    if integrated is None:
        raise RuntimeError("unique_sdk.Integrated is unavailable in the installed SDK; cannot stream natively")
    async_method = getattr(integrated, f"{method_name}_async", None)
    if callable(async_method):
        return async_method, True
    method = getattr(integrated, method_name, None)
    if not callable(method):
        raise RuntimeError(f"unique_sdk.Integrated.{method_name} is unavailable in the installed SDK")
    return method, False


def _extract_stream_text(payload: Any) -> str:
    """Pull the final answer text out of whatever the Integrated streaming call returns.

    Defensive on purpose: the Unique reference documents the parameters of these two methods but not their return
    type, so this handles a plain string, an object/dict carrying the text, and an iterator of chunks. Narrow this
    down to the one real shape once you have seen a live response in the client environment.
    """
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if hasattr(payload, "to_dict") and callable(payload.to_dict):
        payload = payload.to_dict()
    if isinstance(payload, dict):
        for key in ("text", "message", "content", "answer"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict) and isinstance(value.get("text"), str):
                return value["text"]
        return ""
    for key in ("text", "message", "content", "answer"):
        value = getattr(payload, key, None)
        if isinstance(value, str) and value:
            return value
    if hasattr(payload, "__iter__"):  # a generator of chunks: drain it and join the deltas
        return "".join(_extract_stream_text(chunk) for chunk in payload)
    return ""


def _plain(value: Any) -> Any:
    """An SDK object (a dict subclass with to_dict) as plain JSON-safe data, so it can sit in the graph state."""
    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _describe_payload(payload: Any, data: Any) -> str:
    """The shape of what the SDK returned, in one line: field NAMES only, never their values.

    This is the one question the published reference does not answer - whether `chat_stream_completion` returns
    `{"message": {...}}` or the message itself - and the one a single live run settles for good. Values are left
    out on purpose: the answer text and the RM's data must never reach a diagnostic log.
    """
    if not isinstance(data, dict):
        return f"type={type(payload).__name__} shape=not_a_dict as={type(data).__name__}"
    message = data.get("message")
    nested = isinstance(message, dict)
    fields = sorted(message) if nested else sorted(data)
    return (
        f"type={type(payload).__name__} shape={'envelope' if nested else 'bare_or_unknown'} "
        f"top_keys={sorted(data)} message_keys={fields} "
        f"has_text={'text' in fields} has_originalText={'originalText' in fields} "
        f"has_references={'references' in fields} has_usage={'usage' in data}"
    )


def _describe_references(references: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Unique's returned references as (sequenceNumber, sourceId) pairs: the half of the marker mapping it owns."""
    return [(str(ref.get("sequenceNumber")), str(ref.get("sourceId") or "")) for ref in references[:10]]


def _parse_stream_result(payload: Any) -> NativeStreamResult:
    """Read `Integrated.StreamCompletionResult` ({message, toolCalls, usage}) into a NativeStreamResult.

    `message` is the saved assistant message: `text` is what the RM sees (markers rendered as <sup>k</sup>) and
    `originalText` is the model's own text with its [sourceN] markers. Older platforms may leave originalText out;
    the text then stands in for it and the caller treats the markers as unreadable.
    """
    data = _plain(payload) if payload is not None else {}
    # DIAGNOSTIC (scenario A - the return shape). Remove once the live shape is known and _parse_stream_result
    # reads it directly: until then this line is the only record of what the SDK actually hands back.
    logger.info("[UNIQUE] native_stream_payload %s", _describe_payload(payload, data))
    if isinstance(data, str):
        return NativeStreamResult(original_text=data, rendered_text=data)
    message = data.get("message") if isinstance(data, dict) else None
    message = message if isinstance(message, dict) else {}
    rendered = str(message.get("text") or "")
    original = str(message.get("originalText") or message.get("original_text") or "")
    references = [ref for ref in (message.get("references") or []) if isinstance(ref, dict)]
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    stopped = bool(data.get("stoppedByUser") or data.get("stopped_by_user") or message.get("stoppedByUser"))
    # DIAGNOSTIC (scenarios A + B). original_chars=0 with rendered_chars>0 means the platform sends no
    # originalText; both 0 means the shape above was read wrong. The pairs are Unique's half of the marker
    # mapping: compare their sourceIds with the ids logged by native_stream_context_sent.
    logger.info(
        "[UNIQUE] native_stream_parsed original_chars=%s rendered_chars=%s sups_rendered=%s "
        "unique_refs_seq_and_source=%s stopped_by_user=%s",
        len(original), len(rendered), rendered.count("<sup>"), _describe_references(references), stopped,
    )
    return NativeStreamResult(
        original_text=original, rendered_text=rendered, references=references, usage=usage, stopped_by_user=stopped
    )


async def _call_integrated(method_name: str, payload: dict[str, Any]) -> Any:
    method, is_async = _resolve_integrated(method_name)
    if is_async:
        return await method(**payload)
    # The sync call blocks until the stream finishes, so it goes to a thread.
    return await asyncio.to_thread(lambda: method(**payload))


async def _run_integrated(method_name: str, payload: dict[str, Any]) -> str:
    response = await _call_integrated(method_name, payload)
    text = await asyncio.to_thread(_extract_stream_text, response)  # a generator is never drained on the loop
    logger.info("[UNIQUE] integrated_stream_completed method=%s chars=%s", method_name, len(text))
    return text


def _integrated_base(ctx: UniqueChatContext, method_name: str) -> dict[str, Any]:
    """Fields every Integrated streaming call needs; raises when the turn cannot provide them."""
    if not can_stream(ctx):
        raise RuntimeError("No placeholder assistant message to stream into (payload.assistantMessage.id is empty)")
    if not ctx.user_message_id:
        raise RuntimeError(f"Integrated.{method_name} needs userMessageId (payload.userMessage.id)")
    if not ctx.assistant_id:
        raise RuntimeError(f"Integrated.{method_name} needs assistantId (payload.assistantId)")
    return {
        **ctx.identity,
        "assistantMessageId": ctx.message_id,
        "userMessageId": ctx.user_message_id,
        "assistantId": ctx.assistant_id,
        "chatId": ctx.chat_id,
    }


async def stream_final_answer(
    ctx: UniqueChatContext,
    messages: list[Any],
    *,
    model: str = "",
    start_text: str = "",
    search_context: list[dict[str, Any]] | None = None,
    debug_info: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    timeout_ms: int | None = None,
) -> NativeStreamResult:
    """Stream the final answer with `Integrated.chat_stream_completion` and return what Unique saved.

    Unique makes the model call, pushes tokens to the frontend and saves the message itself, so nothing here relays
    chunks. With `search_context` (see build_search_context) it also resolves the [sourceN] markers into <sup>k</sup>
    while streaming and attaches the cited references, so the RM never sees a raw marker.

    Requires the placeholder message, the RM's message and the assistant id; raises if any is missing.
    """
    payload = _integrated_base(ctx, "chat_stream_completion")
    payload["messages"] = to_unique_messages(messages)
    # Only send what the caller set: the SDK rejects unknown/None values on some releases.
    if model:
        payload["model"] = model
    if start_text:
        payload["startText"] = start_text
    if search_context:
        payload["searchContext"] = search_context
    if debug_info is not None:
        payload["debugInfo"] = debug_info
    if options:
        payload["options"] = options
    if timeout_ms is not None:
        payload["timeout"] = timeout_ms  # milliseconds, per the Unique reference

    # DIAGNOSTIC. The keys we send, against the published reference: it documents neither `assistantId` (we send
    # it) nor `title` / `description` inside searchContext (we send those too), and does not say whether unknown
    # keys are rejected. If the call fails right after this line, these are the first things to drop.
    logger.info(
        "[UNIQUE] native_stream_request keys=%s search_context_entries=%s timeout_ms=%s model=%s",
        sorted(payload), len(search_context or []), timeout_ms, model or "(space default)",
    )
    result = _parse_stream_result(await _call_integrated("chat_stream_completion", payload))
    logger.info(
        "[UNIQUE] native_stream_completed chat_id=%s model=%s sources=%s original_chars=%s rendered_chars=%s "
        "references=%s stopped_by_user=%s",
        ctx.chat_id, model or "-", max(0, len(search_context or []) - 1), len(result.original_text),
        len(result.rendered_text), len(result.references), result.stopped_by_user,
    )
    return result


async def stream_responses_answer(ctx: UniqueChatContext, input_text: str, *, model: str = "") -> str:
    """Stream the final answer with `Integrated.responses_stream` (Responses API) and return the finished text.

    The Responses-API twin of `stream_final_answer`: it takes a single `input` string instead of a message list.
    Reach for this only if the tenant's models are exposed through the Responses API. Not wired in.
    """
    payload = _integrated_base(ctx, "responses_stream")
    payload["input"] = input_text
    if model:
        payload["model"] = model
    return await _run_integrated("responses_stream", payload)


# ==============================================================================================================
# INTEGRATION NOTES - how the native stream is wired today, and what is deliberately left for later.
# ==============================================================================================================
#
# FLOW (UNIQUE_NATIVE_STREAMING on, the default)
#   webhook / recovery set `current_chat_context` (app/services/unique_chat.py) for the turn.
#   final_agent node -> FinalAgent.write(stream_to_chat=True) -> LLMRouter.stream_to_chat -> stream_final_answer.
#   Only when: the turn has a placeholder message, the RM message id and the assistant id (can_stream_natively),
#   and the router's primary model is served by Unique (LLMRouter.native_stream_model).
#   final_draft (PARALLEL_SUFFICIENCY_AND_FINAL) and the timeout salvage never stream: what they write may be
#   discarded or is written after the turn ran out of time.
#
# CITATIONS - Unique owns the rendering of a natively streamed answer
#   build_search_context sends our ReferenceManager sources as searchContext with entry N = [sourceN] (entry 0 is
#   a placeholder, because ReferenceManager numbers from 1 and Unique indexes from 0). Unique resolves the markers
#   into <sup>k</sup> while streaming and attaches the cited references, so the RM never sees a raw marker.
#   Our own checks still run on the model's original text (FinalAgent._accept_native): invented markers, missing
#   citations or a rendering without references fall back to the old path, whose write overwrites the message.
#   OLD LOGIC KEPT, CURRENTLY NOT USED FOR NATIVE ANSWERS: render_references / write_assistant_message
#   (app/services/unique_chat.py) still render [sourceN] with ReferenceManager for every other reply. To make
#   ReferenceManager the owner of native answers as well, deliver them with write_assistant_message(text=reply,
#   citations=citations) instead of write_streamed_message (webhook._deliver / unique_chat.deliver_reply).
#
# FALLBACK
#   A native stream that raises or returns nothing -> the normal ainvoke chain (all fallback models). Its answer is
#   delivered with the existing replay (UNIQUE_STREAM_REPLY) and our write, which replaces any partial streamed text.
#
# TO VERIFY ON THE TENANT (not observable from this code)
#   - the <sup>k</sup> numbering Unique uses (first appearance or position) and the fields of its reference cards;
#   - that the response carries message.originalText (without it, markers are rebuilt from <sup>k</sup> + sourceId);
#   - that a turn cut off by TURN_TIMEOUT_SECONDS mid-stream does not keep streaming after the timeout reply.
#
# NOT WIRED: stream_live_text (piece 1, relay of a token stream we hold) and stream_responses_answer (piece 3).
