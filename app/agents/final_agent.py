"""Final agent: the LLM writes the structured markdown answer; code only keeps citations honest."""

from __future__ import annotations

import re
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.agents.base import BaseAgent
from app.agents.formatting import (
    format_empty_lookups,
    format_entities,
    format_hitl_records,
    format_metadata_block,
    format_retrieval_issues,
    format_sufficiency_report,
)
from app.components.llm_call_context import llm_call
from app.components.messages import extract_text
from app.graph.state import GraphState
from app.constants import FALLBACK_FINAL_ANSWER, NODE_FINAL_AGENT
from app.observability import llm_output_view, record_current_failure
from app.prompts.final_agent import (
    FINAL_AGENT_SYSTEM_PROMPT,
    FINAL_AGENT_USER_TEMPLATE,
    FINAL_CITE_INSTRUCTION,
    FINAL_REGENERATE_INSTRUCTION,
)
from app.schemas.agent import CitationItem
from app.schemas.final_response import FinalAnswer
from app.schemas.orchestrator import ExtractedEntities
from app.services.citations import ReferenceManager, readable_answer, with_reference_sources
from app.services.unique_chat import current_chat_context, native_streaming_enabled
from app.services.unique_streaming import NativeStreamResult, build_search_context, can_stream_natively
from app.utils.logger import logger, preview
from app.utils.markdown import tidy_markdown
from app.utils.timeouts import node_timeout_seconds

_MARKER_RE = re.compile(r"\[source\d+\]", re.IGNORECASE)
_SUP_RE = re.compile(r"<sup>\s*(\d+)\s*</sup>")


def _allowed(references: list[dict[str, Any]]) -> set[str]:
    return {str(ref["marker"]).lower() for ref in references}


def _markers_from_rendered(
    rendered: str, unique_references: list[dict[str, Any]], references: list[dict[str, Any]]
) -> str:
    """Rebuild [sourceN] markers from Unique's rendered text, for a platform that returns no originalText.

    Each <sup>k</sup> is matched to Unique's reference with sequenceNumber k, and through its sourceId to the source
    we sent in searchContext. A superscript that cannot be matched is dropped.
    """
    marker_by_source = {str(ref.get("content_id") or ""): str(ref["marker"]) for ref in references}
    marker_by_sequence: dict[str, str] = {}
    for ref in unique_references:
        marker = marker_by_source.get(str(ref.get("sourceId") or ""))
        if marker:
            marker_by_sequence[str(ref.get("sequenceNumber"))] = marker
    return _SUP_RE.sub(lambda m: marker_by_sequence.get(m.group(1), ""), rendered)


def _mapping_evidence(
    streamed: NativeStreamResult, references: list[dict[str, Any]], text: str
) -> str:
    """Both sides of the [sourceN] mapping in one line, for a log that settles how Unique resolved our markers.

    The published reference does not say whether [sourceN] resolves by position in searchContext or by an entry's
    sequenceNumber. resolved_markers answers it: each of Unique's references is taken back through its sourceId to
    the source we sent, so the marker it stands for is named. When resolved_markers does not match cited_markers,
    the mapping in build_search_context is wrong and the citations would point at the wrong documents.
    """
    marker_by_source = {str(ref.get("content_id") or ""): str(ref.get("marker") or "") for ref in references}
    resolved = [
        (str(ref.get("sequenceNumber")), marker_by_source.get(str(ref.get("sourceId") or "")) or "UNMATCHED")
        for ref in streamed.references[:10]
    ]
    return (
        f"cited_markers={sorted({m.lower() for m in _MARKER_RE.findall(text)})} "
        f"rendered_sups={_SUP_RE.findall(streamed.rendered_text)[:10]} resolved_markers={resolved} "
        f"original_chars={len(streamed.original_text)} rendered_chars={len(streamed.rendered_text)}"
    )


def strip_unknown_markers(text: str, references: list[dict[str, Any]]) -> str:
    """Remove [sourceN] markers the model invented, then tidy the spacing it wrote or the removal left behind.

    The tidy step is whitespace only (see app/utils/markdown.py): it closes the gap a removed marker leaves,
    drops padding the model added, and keeps list indentation, which a blanket space collapse would flatten.
    """
    allowed = {str(ref["marker"]).lower() for ref in references}
    cleaned = _MARKER_RE.sub(lambda m: m.group(0) if m.group(0).lower() in allowed else "", text)
    return tidy_markdown(cleaned)


def select_cited_references(text: str, references: list[dict[str, Any]]) -> list[dict[str, Any]]:
    used = {marker.lower() for marker in _MARKER_RE.findall(text)}
    return [ref for ref in references if str(ref["marker"]).lower() in used]


class FinalAgent(BaseAgent):
    async def write(
        self, state: GraphState, *, extra_instruction: str = "", stream_to_chat: bool = False
    ) -> FinalAnswer:
        """Write the answer for this state.

        `extra_instruction` is appended as a final instruction after the evidence, for a turn that needs the
        answer written under a condition the state cannot express — today only a turn that ran out of time
        (app/graph/salvage.py), which must answer from the evidence gathered so far and name what is missing.
        It is carried into the regenerate and add-citations retries too, so a retry cannot drop the condition.

        `stream_to_chat` lets Unique stream the first attempt live into the RM's message (real streaming), when the
        turn has a chat to stream into and its primary model is served by Unique. Only the final answer node asks
        for it: a draft that may be discarded, or a salvaged reply, must never be shown while it is written.
        """
        references = state.get("citation_references") or []
        user_prompt = FINAL_AGENT_USER_TEMPLATE.format_map(
            {
                "resolved_query": state.get("resolved_query", ""),
                "rm_message": state.get("user_message", ""),
                "context_block": format_metadata_block(state.get("metadata") or {}),
                "known_entities": format_entities(state.get("entities") or ExtractedEntities()),
                "evidence": "\n\n".join((state.get("evidence") or {}).values()) or "(no agent output)",
                "source_markers": ReferenceManager.from_citations(references).build_reference_context() or "(none)",
                "retrieval_issues": format_retrieval_issues(state.get("agent_results") or {}),
                "empty_lookups": format_empty_lookups(state.get("agent_results") or {}),
                "sufficiency_report": format_sufficiency_report(state.get("sufficiency")),
                "settled_with_rm": format_hitl_records(state.get("hitl_records") or []) or "(nothing asked)",
            }
        )
        logger.debug("[FINAL] user_prompt=%s", preview(user_prompt))
        messages = [SystemMessage(content=FINAL_AGENT_SYSTEM_PROMPT), HumanMessage(content=user_prompt)]
        if extra_instruction:
            messages.append(HumanMessage(content=extra_instruction))
        text, regenerated, failure, native = "", False, None, None
        try:
            # LLM-level retries with back-off already happen in the router; this handles unusable output.
            with llm_call("answer"):
                streamed = await self._stream_natively(messages, references) if stream_to_chat else None
                if streamed is not None:
                    text, native = self._accept_native(streamed, references)
                else:
                    text = await self._generate(messages, references)
            if not text:
                native = None  # nothing usable was streamed: the normal path below writes and delivers the answer
                regenerated = True  # empty or blocked: once more with a stricter instruction
                with llm_call("regenerate"):
                    text = await self._generate(
                        [*messages, HumanMessage(content=FINAL_REGENERATE_INSTRUCTION)], references
                    )
        except Exception as exc:
            failure = exc
        if text and references and not select_cited_references(text, references):
            cited_text = await self._add_citations(messages, text, references)
            if cited_text != text:
                native = None  # the streamed answer was rewritten, so ours replaces what Unique showed
            text = cited_text
        cited = select_cited_references(text, references) if text else []
        degraded = not text
        log = logger.error if degraded else (logger.warning if regenerated else logger.info)
        log(
            "[FINAL] completed degraded=%s regenerated=%s native_stream=%s verdict=%s evidence_agents=%s "
            "references=%s cited=%s reply_length=%s reply=%s",
            degraded, regenerated, native is not None, getattr(state.get("sufficiency"), "verdict", "-"),
            list((state.get("evidence") or {}).keys()), len(references), len(cited), len(text),
            preview(text or FALLBACK_FINAL_ANSWER),
            exc_info=failure,
        )
        if degraded:
            record_current_failure(
                failure or "the model returned no usable text, also after the stricter regenerate",
                where="final answer could not be written; sent the fallback answer",
                kind="fallback",
            )
            return FinalAnswer(markdown=FALLBACK_FINAL_ANSWER, citations=[], degraded=True)
        return FinalAnswer(markdown=text, citations=[CitationItem(**ref) for ref in cited], native=native)

    async def _stream_natively(self, messages: list, references: list[dict[str, Any]]) -> NativeStreamResult | None:
        """Let Unique stream the answer live into the RM's message; None whenever that is not possible or failed.

        Never raises: a failed stream (Unique unreachable, SDK without Integrated, model not served by Unique) falls
        back to the normal call, whose answer then overwrites whatever partial text was streamed.
        """
        chat = current_chat_context.get()
        stream = getattr(self.llm, "stream_to_chat", None)
        native_model = getattr(self.llm, "native_stream_model", None)
        if not (native_streaming_enabled() and can_stream_natively(chat) and callable(stream) and callable(native_model)):
            return None
        if not native_model():
            return None  # LLMaaS / non-Unique primary model: normal call, then the replay at delivery
        try:
            with llm_output_view(lambda reply: readable_answer(reply, references)):  # the trace shows real citations
                result = await stream(
                    messages,
                    chat=chat,
                    search_context=build_search_context(references),
                    timeout_ms=int(node_timeout_seconds(NODE_FINAL_AGENT) * 1000),
                )
        except Exception as exc:
            logger.warning("[FINAL] native_stream_failed error=%s: %s; answering with the normal call",
                           type(exc).__name__, exc, exc_info=True)
            return None
        if not (result.original_text.strip() or result.rendered_text.strip()):
            logger.warning("[FINAL] native_stream_empty; answering with the normal call")
            return None
        return result

    def _accept_native(
        self, streamed: NativeStreamResult, references: list[dict[str, Any]]
    ) -> tuple[str, dict[str, Any] | None]:
        """(the answer text with its [sourceN] markers, the native delivery to keep or None).

        The same citation checks as a normal answer run on the model's own text. Unique's rendering is kept only
        when it matches what those checks accept; otherwise the text goes the normal delivery path, which overwrites
        the streamed message with our own rendering.
        """
        original = streamed.original_text.strip() or _markers_from_rendered(
            streamed.rendered_text, streamed.references, references
        )
        text = strip_unknown_markers(original, references)
        invented = sorted({m for m in _MARKER_RE.findall(original) if m.lower() not in _allowed(references)})
        cited = select_cited_references(text, references)
        rendered_ok = not cited or ("<sup>" in streamed.rendered_text and bool(streamed.references))
        if invented or not rendered_ok or not streamed.rendered_text.strip():
            logger.warning(
                "[FINAL] native_stream_replaced invented_markers=%s cited=%s unique_references=%s; delivering our own "
                "rendering over the streamed text | %s",
                invented, len(cited), len(streamed.references), _mapping_evidence(streamed, references, text),
            )
            return text, None
        # DIAGNOSTIC (scenario B). Logged on the kept path too: today's check only asks that some <sup> and some
        # reference exist, never that they point at the sources the model cited, so an answer can be accepted
        # with its citations mapped to the wrong documents. resolved_markers is where that would show.
        logger.info("[FINAL] native_stream_accepted %s", _mapping_evidence(streamed, references, text))
        # Unique labels its references with its own knowledge-base source; ours is written back with them.
        return text, {"rendered_text": streamed.rendered_text, "references": with_reference_sources(streamed.references, references)}

    async def _add_citations(self, messages: list, text: str, references: list[dict[str, Any]]) -> str:
        """Sources exist but the answer cites none, so the UI would show no references: ask once to add them."""
        try:
            with llm_call("add_citations"):
                cited_text = await self._generate(
                    [*messages, AIMessage(content=text), HumanMessage(content=FINAL_CITE_INSTRUCTION)], references
                )
        except Exception:
            logger.warning("[FINAL] add_citations_failed; keeping the uncited answer", exc_info=True)
            return text
        if cited_text and select_cited_references(cited_text, references):
            logger.info("[FINAL] citations_added references=%s", len(select_cited_references(cited_text, references)))
            return cited_text
        logger.warning("[FINAL] answer_without_citations references=%s; keeping the first answer", len(references))
        return text

    async def _generate(self, messages: list, references: list[dict[str, Any]]) -> str:
        # The LLM span records the reply with its citations resolved, as the RM reads it; the model's text is unchanged.
        with llm_output_view(lambda reply: readable_answer(reply, references)):
            response = await self.llm.ainvoke(messages)
        return strip_unknown_markers(extract_text(response.content).strip(), references)
