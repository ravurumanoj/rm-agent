"""One shape for every question put to the RM mid-turn, and for the answer that comes back.

Every place that needs the RM to decide something — the orchestrator, the sufficiency check, the portfolio
agent — builds a HitlRequest and gets a HitlAnswer. Nothing in here knows about Unique, the graph or agents, so
it can be lifted into another project as is.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.constants import (
    HITL_SOURCE_DECLINED,
    HITL_SOURCE_DEFAULT,
    HITL_SOURCE_NONE,
    HITL_SOURCE_RM,
    HITL_TEXT_LABEL,
)
from app.utils.humanize import duration_phrase


class HitlOption(BaseModel):
    """One choice on the card: what the RM reads, and what the code acts on."""

    value: str = Field(..., description="What the code acts on when this option is picked.")
    label: str = Field(..., description="What the RM reads on the card.")

    @classmethod
    def of(cls, text: str) -> HitlOption:
        """An option whose label is also its value: the usual case for a plain list of choices."""
        return cls(value=text, label=text)


class HitlRequest(BaseModel):
    """A question to put to the RM. Options are offered as a selector; free text as a box under them."""

    question: str = Field(..., description="The question, in the RM's own terms.")
    options: list[HitlOption] = Field(default_factory=list, description="Choices; empty means free text only.")
    allow_text: bool = Field(default=True, description="Offer a free-text box as well as the choices.")
    text_label: str = Field(default=HITL_TEXT_LABEL, description="Label of the free-text box.")
    # Empty means there is no safe default: an unanswered question then falls through to the caller's own
    # no-answer handling rather than the turn guessing on the RM's behalf.
    default_value: str = Field(default="", description="Taken when nobody answers in time; empty if none is safe.")
    default_label: str = Field(default="", description="How the default reads in the chat; falls back to the value.")

    @classmethod
    def of(
        cls,
        question: str,
        options: list[str] | None = None,
        *,
        allow_text: bool = True,
        default: str = "",
        text_label: str = HITL_TEXT_LABEL,
    ) -> "HitlRequest":
        """Build a request from plain strings, which is how every caller has its choices to hand.

        A default that is not one of the options is dropped: assuming something the RM was never offered
        would be worse than asking again.
        """
        choices = [HitlOption.of(text) for text in (options or []) if text.strip()]
        safe_default = default if any(choice.value == default for choice in choices) else ""
        return cls(
            question=question,
            options=choices,
            allow_text=allow_text,
            text_label=text_label,
            default_value=safe_default,
        )

    @property
    def has_default(self) -> bool:
        return bool(self.default_value.strip())

    @property
    def wants_text(self) -> bool:
        """A text box is shown whenever one is asked for, and always when there is nothing to pick from."""
        return self.allow_text or not self.options


class ClarificationDraft(BaseModel):
    """A whole question written by a model: the wording and the choices, in the shape an LLM produces easily.

    Kept separate from HitlRequest so the model never has to emit nested option objects.
    """

    question: str = Field(..., description="The question, one or two sentences, in the RM's own terms.")
    options: list[str] = Field(
        default_factory=list,
        description="Two to four short choices, each a complete answer on its own. Empty for an open question.",
    )
    allow_text: bool = Field(default=True, description="Also offer a free-text box next to the options.")
    default_option: str = Field(
        default="",
        description="One of options, word for word, to assume if nobody answers. Empty when no default is safe.",
    )

    def to_request(self) -> HitlRequest:
        return HitlRequest.of(
            self.question, self.options, allow_text=self.allow_text, default=self.default_option
        )


class HitlAnswer(BaseModel):
    """What the RM decided, or what was assumed on their behalf. Recorded so later steps can say what was used."""

    question: str = ""
    choice: str = Field(default="", description="Value of the option the RM picked.")
    text: str = Field(default="", description="What the RM typed into the free-text box.")
    source: str = Field(default=HITL_SOURCE_NONE, description="rm | default | none | declined")
    waited_ms: int = Field(default=0, description="How long the turn waited; excluded from its time limits.")

    @property
    def answered(self) -> bool:
        """The turn learnt something it can act on, whether from the RM or from the question's own default."""
        return self.source in (HITL_SOURCE_RM, HITL_SOURCE_DEFAULT)

    @property
    def value(self) -> str:
        """The single thing to act on: the option picked, or the text typed when nothing was picked."""
        return self.choice or self.text

    def describe(self) -> str:
        """One line for the chat saying what is being used, so the RM never has to guess (requirement 3)."""
        if self.source == HITL_SOURCE_RM:
            used = f"Going ahead with: {self.value}" if self.value else "Going ahead with your answer"
            return f"{used} (you added: {self.text})" if self.choice and self.text else used
        if self.source == HITL_SOURCE_DEFAULT:
            waited = duration_phrase(self.waited_ms / 1000) if self.waited_ms else "the time allowed"
            return f"No answer within {waited}, so going ahead with: {self.value}"
        if self.source == HITL_SOURCE_DECLINED:
            return "You dismissed the question, so continuing with what I already have"
        return "No answer, so continuing with what I already have"
