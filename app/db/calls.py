"""One blocking database call, run in a worker thread and timed, so every round trip is visible under DEBUG.

    stored = await db_call("history.read", _read, chat_id, assistant_id)

It is a drop-in replacement for ``await asyncio.to_thread(fn, ...)``: it returns what `fn` returns and re-raises
what `fn` raises, so no caller's error handling changes. The only thing it adds is one DEBUG line per call —
which call it was, how long it took and how much came back — because that is what separates a slow turn from a
failing one, and a store that was never reached from one that answered with nothing.

Failures are logged here at DEBUG only: every caller in this app already reports its own failures with the
consequence for the turn, and the same failure twice at WARNING would be noise.

Nothing of the data itself is logged: counts and row numbers only, never a row.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

from app.utils.logger import logger


def _describe(result: Any) -> str:
    """What came back, in a form that is safe to log."""
    if result is None:
        return "-"
    if isinstance(result, bool):
        return str(result)
    if isinstance(result, int):  # the stores' writes return how many rows they changed
        return f"rows={result}"
    if isinstance(result, (list, tuple, set, dict)):
        return f"items={len(result)}"
    return type(result).__name__


async def db_call(label: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run `fn(*args, **kwargs)` in a thread. `label` names the call in the log, e.g. "checkpoint.save"."""
    started = time.perf_counter()
    try:
        result = await asyncio.to_thread(fn, *args, **kwargs)
    except Exception as exc:
        logger.debug(
            "[DB] call=%s failed duration_ms=%s error=%s: %s",
            label, int((time.perf_counter() - started) * 1000), type(exc).__name__, exc,
        )
        raise
    logger.debug(
        "[DB] call=%s ok duration_ms=%s result=%s",
        label, int((time.perf_counter() - started) * 1000), _describe(result),
    )
    return result
