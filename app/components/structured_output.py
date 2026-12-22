"""Provider-agnostic structured LLM output: JSON in the prompt, Pydantic validation, repair retries.

Usage:
    decision = await invoke_structured(llm, messages, MySchema, label="router", post_validate=check)
`post_validate` may raise ValueError to reject an otherwise valid object; the message is fed back to the model.

How a model reply is handled:
1. Output that is almost valid JSON (a missing closing brace, a trailing comma, an unclosed string): repaired
   locally with json_repair, with no LLM call.
2. Output that still is not parseable JSON: one pass of LangChain's OutputFixingParser (langchain-classic), which
   shows the model the schema, its broken output and the parse error, and asks it to find the cause and fix it.
3. Schema or post_validate rejections: a reprompt inside the original conversation, so the model fixes the
   content with full context. The fixer is not used here: without the conversation it would invent content.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, TypeVar

from json_repair import repair_json
from langchain_classic.output_parsers.fix import OutputFixingParser
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.output_parsers import BaseOutputParser, StrOutputParser
from langchain_core.prompt_values import PromptValue
from langchain_core.prompts import PromptTemplate
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel

from app.components.llm_call_context import llm_call
from app.components.messages import extract_text
from app.components.text_preview import preview

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

# OutputFixingParser's prompt for output that could not be parsed (variables: instructions, completion, error).
JSON_FIX_PROMPT = PromptTemplate.from_template(
    """The output below was meant to be one JSON object following these instructions, but it is not valid JSON.

Instructions:
{instructions}

Output:
{completion}

Parse error:
{error}

First find why it failed, using the parse error to locate the spot: a missing or extra closing brace or bracket, \
a missing comma or colon, an unclosed string, a quote or line break inside a string that is not escaped, a \
trailing comma, single quotes instead of double quotes, comments, markdown fences or text around the object, or an \
object cut off before its end. Then return the same content as one complete, valid JSON object: change only what \
makes it invalid, never add, drop or reword content. Output the JSON object only."""
)

# Appended to the conversation when a reply is rejected, so the model works out the cause before answering again.
RETRY_INSTRUCTION = """\
That output was rejected: {error}

Before you answer again, find the cause in your previous output:
- Not valid JSON: check that every brace and bracket is closed, every string is closed and uses double quotes, \
quotes and line breaks inside strings are escaped, there is no trailing comma, comment or text outside the \
object, and the object is complete, not cut off.
- Failed the schema or a rule: correct exactly what the error names (a missing field, a wrong type, a value that \
is not allowed, a rule that was broken) and keep every other field as it was.
Then return the complete corrected JSON object only: no markdown fences, no commentary."""


class StructuredOutputError(RuntimeError):
    """Raised when the model never produced output that passes validation."""


def schema_instructions(schema: type[BaseModel]) -> str:
    """Prompt fragment telling the model to answer with JSON for the given schema."""
    return (
        "Respond with a single JSON object that validates against this JSON Schema. "
        "Output JSON only: no markdown fences, no commentary.\n"
        + json.dumps(schema.model_json_schema(), separators=(",", ":"))
    )


def extract_json_object(text: str) -> dict[str, Any]:
    """Return the first JSON object in text, tolerating code fences and surrounding prose.

    Almost-valid JSON (a missing closing brace, a trailing comma) is repaired with json_repair before the next "{"
    is tried, so a cut-off object is never mistaken for one of its own inner objects. The error says why the JSON
    is invalid, so the reprompt can tell the model what to fix.
    """
    decoder = json.JSONDecoder()
    start = text.find("{")
    error: json.JSONDecodeError | None = None
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError as exc:
            error = error or exc
            repaired = repair_json(text[start:], return_objects=True)
            value = repaired if isinstance(repaired, dict) and repaired else None  # nothing recovered: next "{"
            if value is not None:
                log.info("[STRUCTURED] json_repaired error=%s", exc)
        if isinstance(value, dict):
            return value
        start = text.find("{", start + 1)
    raise ValueError(f"Invalid JSON in model output: {error}" if error else "No JSON object found in model output")


class JsonObjectParser(BaseOutputParser[dict]):
    """Parser handed to OutputFixingParser: extracts the JSON object, with the target schema as its instructions."""

    format_instructions: str

    def parse(self, text: str) -> dict[str, Any]:
        try:
            return extract_json_object(text)
        except ValueError as exc:
            raise OutputParserException(f"Output is not a valid JSON object: {exc}", llm_output=text) from exc

    def get_format_instructions(self) -> str:
        return self.format_instructions

    @property
    def _type(self) -> str:
        return "json_object"


async def fix_json_with_llm(llm: Any, schema: type[BaseModel], text: str, *, label: str) -> dict[str, Any] | None:
    """One OutputFixingParser pass over output that is not parseable JSON; None when it cannot help."""

    async def _call_llm(prompt_value: PromptValue) -> AIMessage:
        # The project's LLM (router or test double) is not a LangChain Runnable, so it is adapted here.
        return await llm.ainvoke(prompt_value.to_messages())

    fixer = OutputFixingParser(
        parser=JsonObjectParser(format_instructions=schema_instructions(schema)),
        retry_chain=JSON_FIX_PROMPT | RunnableLambda(_call_llm) | StrOutputParser(),
        max_retries=1,
        legacy=False,
    )
    try:
        with llm_call("output_fixer"):
            payload = await fixer.aparse(text)
    except Exception as exc:  # best effort: the contextual reprompt still follows
        log.warning("[STRUCTURED] fixer_failed label=%s error=%s", label, preview(str(exc)))
        return None
    return payload


async def invoke_structured(
    llm: Any,
    messages: list[BaseMessage],
    schema: type[T],
    *,
    label: str,
    max_attempts: int = 2,
    post_validate: Callable[[T], T] | None = None,
    on_retry: Callable[[int, Exception], None] | None = None,
) -> T:
    """Call the LLM until its JSON validates against schema (and post_validate), up to max_attempts.

    on_retry(attempt, error) runs when a rejected reply is asked again, e.g. to trace why it was rejected.
    """
    conversation = list(messages)
    last_error: Exception | None = None
    fixer_used = False

    for attempt in range(1, max(1, max_attempts) + 1):
        text = extract_text((await llm.ainvoke(conversation)).content)
        fixed = False
        try:
            try:
                payload = extract_json_object(text)
            except ValueError:
                if fixer_used:  # at most one fixer call per request, to bound the extra LLM cost
                    raise
                fixer_used = True
                payload = await fix_json_with_llm(llm, schema, text, label=label)
                if payload is None:
                    raise
                fixed = True
            result = schema.model_validate(payload)
            result = post_validate(result) if post_validate else result
            # A repaired or retried success is worth seeing at info; a clean first-attempt success is routine.
            (log.info if fixed or attempt > 1 else log.debug)(
                "[STRUCTURED] ok label=%s attempt=%s/%s fixed_by_output_fixer=%s result=%s",
                label, attempt, max_attempts, fixed, preview(result),
            )
            return result
        except ValueError as exc:
            last_error = exc
            log.warning(
                "[STRUCTURED] rejected label=%s attempt=%s/%s error=%s raw=%s",
                label, attempt, max_attempts, preview(str(exc)), preview(text),
            )
            if on_retry is not None and attempt < max(1, max_attempts):
                on_retry(attempt, exc)
            conversation = [
                *conversation,
                AIMessage(content=text),
                HumanMessage(content=RETRY_INSTRUCTION.format(error=exc)),
            ]

    log.error("[STRUCTURED] gave_up label=%s attempts=%s last_error=%s", label, max_attempts, preview(str(last_error)))
    raise StructuredOutputError(f"{label}: no valid output after {max_attempts} attempts: {last_error}")
