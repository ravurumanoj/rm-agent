"""Schema for the final agent's output."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.schemas.agent import CitationItem


class FinalAnswer(BaseModel):
    """Structured markdown answer plus the citations it actually uses."""

    markdown: str = Field(..., description="Answer text in structured markdown with [sourceN] markers.")
    citations: list[CitationItem] = Field(
        default_factory=list,
        description="Only the sources referenced by a [sourceN] marker in the markdown.",
    )
    degraded: bool = Field(
        default=False, description="True when generation failed and the safe disclaimer was returned instead."
    )
    native: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Set when Unique streamed this exact answer into the RM's message (real streaming): "
            "{'rendered_text': the text Unique saved with its <sup>k</sup> references, 'references': the "
            "Message.Reference list Unique attached}. None when the answer still has to be delivered by us."
        ),
    )
