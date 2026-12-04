"""Fire-and-forget async work that still runs in order, and can be drained when it has to be finished.

    writer = BackgroundWriter("checkpoint")
    writer.submit(lambda: store.save(run_id, snapshot), label="stage=2")   # returns at once
    ...
    await writer.drain(timeout=10)   # before anything that must not race with those writes

Why it exists: awaiting a database write puts that write's latency on the caller's critical path even when the
caller never uses its result. Submitting it here takes it off that path without losing the two properties that
make a sequence of writes safe:

* Order. Each submitted call starts only once the previous one has finished, so two writes to the same row can
  never land out of order.
* A point where they are finished. drain() waits for everything still queued, so the caller can then close or
  overwrite whatever those writes touch.

Failures are logged and swallowed: background work is work the caller has already decided it can afford to lose.

Self-contained (stdlib only), so it is reusable as it is in any asyncio project.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

_log = logging.getLogger(__name__)

Work = Callable[[], Awaitable[object]]


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


class BackgroundWriter:
    """A serial queue of fire-and-forget coroutines, running on the loop that submits them."""

    def __init__(self, name: str, *, log: logging.Logger | None = None) -> None:
        self._name = name
        self._log = log or _log
        self._tail: asyncio.Task | None = None  # the last task queued; every new one waits for it
        self._pending = 0

    @property
    def pending(self) -> int:
        """Submitted calls that have not finished yet."""
        return self._pending

    def submit(self, work: Work, *, label: str = "") -> None:
        """Queue `work` behind whatever is already queued and return immediately. Never raises."""
        previous = self._tail
        self._pending += 1
        self._tail = asyncio.create_task(self._run(previous, work, label), name=f"bg:{self._name}")

    async def _run(self, previous: asyncio.Task | None, work: Work, label: str) -> None:
        if previous is not None:
            # return_exceptions: a predecessor that failed or was cancelled must not take this one with it.
            await asyncio.gather(previous, return_exceptions=True)
        started = time.perf_counter()
        try:
            await work()
        except asyncio.CancelledError:
            self._log.debug("[BG] %s cancelled label=%s", self._name, label or "-")
            raise
        except Exception as exc:
            self._log.warning(
                "[BG] %s failed label=%s duration_ms=%s error=%s: %s",
                self._name, label or "-", _elapsed_ms(started), type(exc).__name__, exc,
            )
        else:
            self._log.debug("[BG] %s done label=%s duration_ms=%s", self._name, label or "-", _elapsed_ms(started))
        finally:
            self._pending -= 1

    async def drain(self, timeout: float = 10.0) -> bool:
        """Wait for everything queued to finish. Never raises.

        True when it all finished; False when the wait ran out, in which case whatever was still queued is
        cancelled — a write that has already reached the database thread still completes, which is why callers
        that must not be overwritten by a late write guard the write itself as well.
        """
        tail, self._tail = self._tail, None
        if tail is None or tail.done():
            return True
        started = time.perf_counter()
        try:
            await asyncio.wait_for(tail, timeout)
        except TimeoutError:
            self._log.warning(
                "[BG] %s drain_timeout after %.0fs pending=%s; the queued work was dropped",
                self._name, timeout, self._pending,
            )
            return False
        except Exception:  # _run already swallows its own failures; this is the last net
            return True
        self._log.debug("[BG] %s drained duration_ms=%s", self._name, _elapsed_ms(started))
        return True

    def cancel(self) -> None:
        """Drop whatever is queued without waiting: its result is no longer wanted."""
        if self._tail is not None and not self._tail.done():
            self._tail.cancel()
            self._log.debug("[BG] %s discarded pending=%s", self._name, self._pending)
        self._tail = None
