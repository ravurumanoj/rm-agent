"""Shared building blocks for tool providers, and deterministic placeholder text (used by the test fakes)."""

from __future__ import annotations

import hashlib
from typing import Any, Protocol

from app.components.react.models import ToolOutput

_WORDS = (
    "client", "portfolio", "allocation", "review", "update", "summary", "quarter", "equity", "fixed", "income",
    "risk", "profile", "balanced", "growth", "discussion", "follow", "action", "noted", "pending", "stable",
    "trend", "benchmark", "mandate", "advisor", "feedback", "position", "exposure", "currency", "liquidity", "plan",
)


class ToolProvider(Protocol):
    """Supplies a ReAct sub-agent's tools for one task (app/tools/mcp/provider.py: McpToolProvider).

    resolve(task) returns the tools, the tool guidance for the system prompt and the connectors that are missing
    or not connected (ResolvedTools)."""

    def resolve(self, task: Any) -> Any: ...


class ExternalAgentClient(Protocol):
    """Single-call client for an external agent (for example one reached through Unique)."""

    async def ask(self, query: str, metadata: dict[str, Any]) -> ToolOutput: ...


def dummy_text(seed: str, *, min_len: int = 100, max_len: int = 200) -> str:
    """Deterministic placeholder text whose length is always within [min_len, max_len]."""
    digest = int(hashlib.sha256(seed.encode("utf-8")).hexdigest(), 16)
    target = min_len + digest % (max_len - min_len + 1)
    words: list[str] = []
    cursor = digest
    while len(" ".join(words)) < target:
        words.append(_WORDS[cursor % len(_WORDS)])
        cursor = cursor // 7 + len(words)
    text = " ".join(words).capitalize()
    return text[: target - 1] + "."
