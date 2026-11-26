"""LLM message and tool helpers."""

from __future__ import annotations

from typing import Any

from langchain_core.utils.function_calling import convert_to_openai_tool


def tool_definition(tool: Any) -> dict[str, Any] | None:
    """A tool as the model sees it, in the OpenAI tool format: {"type": "function", "function": {"name",
    "description", "parameters"}}. None when the tool is unknown or its schema cannot be read."""
    if tool is None:
        return None
    try:
        return convert_to_openai_tool(tool)
    except Exception:  # dynamically loaded tools may expose an unusual schema
        return None


def extract_text(content: Any) -> str:
    """Normalize message content (string, list of parts or None) to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            (part.get("text", "") or part.get("content", "")) if isinstance(part, dict) else str(part)
            for part in content
        )
    return str(content)
