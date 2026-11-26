from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TurnResult:
    reply: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    evaluations: list[dict[str, Any]] = field(default_factory=list)
    # Unique already streamed this reply live (see GraphState.native_reply); None means deliver it ourselves.
    native_reply: dict[str, Any] | None = None
