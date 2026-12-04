"""Time limits read from settings, shared by the graph and by integrations that wait inside a node.

Usage:
    seconds = node_timeout_seconds("admin_agent")   # NODE_TIMEOUT_OVERRIDES entry, else NODE_TIMEOUT_SECONDS
    excuse_wait(93.4)                               # the turn waited on the RM; do not charge it to the work

Why excuse_wait exists: a turn has two deadlines, its own (app/routes/webhook.py) and the running node's
(app/graph/nodes/common.py). Both measure wall-clock time, which is the right thing for work the app is doing
and the wrong thing for time it spends waiting on a human. Each deadline is published here while it is live, so
a wait that is nobody's fault can push both of them out by exactly its own length.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar

from app.config import settings
from app.utils.logger import logger

# The live deadlines, set by whoever opened them and cleared when they close. None means "no deadline here":
# the /agent/chat and /agent/stream entrypoints open no turn limit at all.
current_turn_limit: ContextVar[asyncio.Timeout | None] = ContextVar("current_turn_limit", default=None)
current_node_limit: ContextVar[asyncio.Timeout | None] = ContextVar("current_node_limit", default=None)


def node_timeout_seconds(node: str) -> float:
    """Time limit of one graph node: its NODE_TIMEOUT_OVERRIDES entry, else NODE_TIMEOUT_SECONDS."""
    return float(settings.NODE_TIMEOUT_OVERRIDES.get(node, settings.NODE_TIMEOUT_SECONDS))


def remaining_seconds(reserve: float = 0.0) -> float | None:
    """Time left on the tightest live deadline (the node's, then the turn's), minus `reserve`.

    For work that can stop early and hand back what it has — a map-reduce that would otherwise be cancelled
    mid-call and lose every extract it had finished. `reserve` is what the caller keeps for finishing up.

    None when no deadline is set (the /agent/chat and /agent/stream entrypoints open none), meaning "unbounded".
    Never negative: 0.0 says the deadline is effectively here and no further work should be started.
    """
    deadlines = []
    for holder in (current_node_limit, current_turn_limit):
        limit = holder.get()
        if limit is None:
            continue
        try:
            when = limit.when()
        except Exception:  # not a real Timeout (under test), or already firing
            continue
        if when is not None:
            deadlines.append(when)
    if not deadlines:
        return None
    try:
        now = asyncio.get_running_loop().time()
    except RuntimeError:
        return None
    return max(0.0, min(deadlines) - now - max(0.0, reserve))


def excuse_wait(seconds: float) -> None:
    """Push every live deadline out by a wait that was not the app's work (time spent waiting on the RM).

    Never raises: a deadline that cannot be moved simply is not moved, and the turn keeps its original limit.
    """
    if seconds <= 0:
        return
    for name, holder in (("turn", current_turn_limit), ("node", current_node_limit)):
        limit = holder.get()
        if limit is None:
            continue
        try:
            when = limit.when()
            if when is not None:
                limit.reschedule(when + seconds)
        except Exception:  # expired, already firing, or not a real Timeout under test
            logger.debug("[TIMEOUT] %s_limit_not_extended seconds=%.1f", name, seconds, exc_info=True)
