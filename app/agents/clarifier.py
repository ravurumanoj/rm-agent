"""Writes the question an agent puts to the RM when a lookup cannot finish on its own.

One small structured LLM call. It exists because the situations that need asking — a source that returned some
records and refused others, say — differ too much from each other for a fixed form of words to read well, and
the agent that hit the problem is mid-loop and cannot stop to compose one.

Never fails the run: if the model cannot produce a usable question, a plain one is used instead.
"""

from __future__ import annotations

from langchain_core.messages import HumanMessage, SystemMessage

from app.agents.base import BaseAgent
from app.components.llm_call_context import llm_call
from app.components.structured_output import invoke_structured, schema_instructions
from app.config import settings
from app.observability import record_current_retry
from app.prompts.clarifier import CLARIFIER_SYSTEM_PROMPT, CLARIFIER_USER_TEMPLATE
from app.schemas.hitl import ClarificationDraft
from app.utils.logger import logger, preview


class ClarifierAgent(BaseAgent):
    """Turns a described problem into a question with options the RM can pick from."""

    async def draft(self, situation: str, *, fallback: ClarificationDraft) -> ClarificationDraft:
        """The question to put to the RM. `fallback` is used verbatim if the model cannot write one."""
        system_prompt = CLARIFIER_SYSTEM_PROMPT.format_map(
            {"output_schema": schema_instructions(ClarificationDraft)}
        )
        user_prompt = CLARIFIER_USER_TEMPLATE.format_map({"situation": situation})
        try:
            # Its own LLM span (e.g. llm.portfolio_agent.human_in_the_loop), so this prompt is visible in the trace.
            with llm_call("human_in_the_loop"):
                draft = await invoke_structured(
                    self.llm,
                    [SystemMessage(content=system_prompt), HumanMessage(content=user_prompt)],
                    ClarificationDraft,
                    label="clarifier",
                    max_attempts=settings.AGENT_STRUCTURED_OUTPUT_ATTEMPTS,
                    on_retry=record_current_retry,
                )
        except Exception:
            logger.warning("[CLARIFIER] draft_failed; asking the RM in plain words instead", exc_info=True)
            return fallback
        if not draft.question.strip():
            return fallback
        logger.info("[CLARIFIER] drafted options=%s default=%s question=%s",
                    draft.options, preview(draft.default_option), preview(draft.question))
        return draft
