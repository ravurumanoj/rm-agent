"""Token totals of a block of work (a whole query, one map-reduce step), summed over the LLM calls made inside it.

    with track_token_usage() as usage:
        ...                                   # every LLM call inside adds its counts (llm.record_llm_response)
    set_attributes(span, usage.attributes("app.query"))   # app.query.token_count.total, app.query.llm_call_count, ...

Blocks nest and follow async tasks: a call counts toward every block open around it, so a query's totals include
the calls of its steps and of agents that ran in parallel.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Mapping

_MAX_FAILURE_REASONS = 5
_MAX_MODELS = 8


@dataclass
class TokenUsage:
    llm_calls: int = 0  # completed calls
    prompt: int = 0
    completion: int = 0
    total: int = 0
    estimated: bool = False  # at least one call's counts were estimated because the provider reported none
    failure_reasons: list[str] = field(default_factory=list)  # distinct reasons of failed calls (first few)
    # Models that actually answered inside the block, in the order they were first used. The first is what the
    # block ran on and the rest are fallbacks it fell back to, which is the only honest answer to "which model
    # answered this": the model asked for is not always the one that replied.
    models: list[str] = field(default_factory=list)

    @property
    def model(self) -> str:
        """The block's own model: the first that answered. "" when no call completed."""
        return self.models[0] if self.models else ""

    def attributes(self, prefix: str) -> dict[str, Any]:
        """The totals as span attributes under prefix, e.g. app.query.token_count.total."""
        return {
            f"{prefix}.llm_call_count": self.llm_calls,
            f"{prefix}.token_count.prompt": self.prompt,
            f"{prefix}.token_count.completion": self.completion,
            f"{prefix}.token_count.total": self.total,
            f"{prefix}.token_count.estimated": self.estimated,
            f"{prefix}.models": list(self.models),
        }


_open_blocks: ContextVar[tuple[TokenUsage, ...]] = ContextVar("observability_token_usage", default=())


@contextmanager
def track_token_usage() -> Generator[TokenUsage]:
    """Sum the token counts of every LLM call made inside the block."""
    usage = TokenUsage()
    token = _open_blocks.set((*_open_blocks.get(), usage))
    try:
        yield usage
    finally:
        try:
            _open_blocks.reset(token)
        except ValueError:  # closed from another context (e.g. an abandoned stream generator): nothing to restore
            pass


def add_token_usage(counts: Mapping[str, int] | None, *, estimated: bool = False, model: str = "") -> None:
    """One completed LLM call: its counts ({"prompt", "completion", "total"}) are added to every open block.

    `model` is the model that answered; each block keeps the distinct ones it saw, in first-use order.
    """
    counts = counts or {}
    prompt, completion = counts.get("prompt", 0), counts.get("completion", 0)
    for usage in _open_blocks.get():
        usage.llm_calls += 1
        usage.prompt += prompt
        usage.completion += completion
        usage.total += counts.get("total", prompt + completion)
        usage.estimated = usage.estimated or estimated
        if model and model not in usage.models and len(usage.models) < _MAX_MODELS:
            usage.models.append(model)


def query_token_usage() -> TokenUsage | None:
    """Totals of the outermost open block — the whole query, when start_trace opened it.

    None when no block is open, which is how a caller that runs outside a traced query reads "unknown" rather
    than a misleading zero.
    """
    blocks = _open_blocks.get()
    return blocks[0] if blocks else None


def add_failure_reason(reason: str) -> None:
    """A failed LLM call that records no span of its own: its reason goes to the innermost open block."""
    blocks = _open_blocks.get()
    if not blocks:
        return
    reasons = blocks[-1].failure_reasons
    if reason not in reasons and len(reasons) < _MAX_FAILURE_REASONS:
        reasons.append(reason)
