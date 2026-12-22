"""Named, bounded thread pools for blocking calls, so one kind of work cannot starve another.

    LLM_POOL = BlockingPool("llm", 24)
    reply = await LLM_POOL.run(sdk.ChatCompletion.create, **payload)

Why not `asyncio.to_thread`: it runs everything on the event loop's single default executor, sized
``min(32, cpu_count + 4)`` — five or six workers on a small container. One kind of call then takes every worker
and everything else waits behind it. A handful of parallel map-reduce calls, each seconds to minutes long, will
hold up the database writes, the state serialisation, the MCP tool calls and the poll that notices the RM
pressed Stop. Nothing in the logs says so either: a call waiting for a worker has not started, so the time it
spends queued looks exactly like the call being slow.

Each pool here has its own size and its own queue, so a slow dependency can only ever slow itself down. The
threads are I/O-bound (they sit waiting on an HTTP response), so a pool may hold far more workers than the
machine has cores; what matters is that the pool is large enough for the concurrency its caller allows.

One thing no pool can fix: **cancelling the await does not stop the thread**. The call runs to completion and
holds its worker until it does, so a deadline that fires does not give the worker back. Calls that go through
here need their own timeout as well, which is also what lets a retry or a fallback happen at all — a cancelled
await raises CancelledError, which is a BaseException, so no `except Exception` retry or fallback ever sees it.

Self-contained (stdlib only).
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

_log = logging.getLogger(__name__)


class BlockingPool:
    """One named thread pool. Created on first use, kept for the life of the process."""

    def __init__(self, name: str, max_workers: int, *, log: logging.Logger | None = None) -> None:
        self._name = name
        self._max_workers = max(1, max_workers)
        self._log = log or _log
        self._executor: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def in_flight(self) -> int:
        """Calls currently submitted or running.

        It can undercount: a cancelled await stops being in flight here while its thread is still working.
        """
        return self._in_flight

    def _pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._max_workers, thread_name_prefix=f"blocking-{self._name}"
                )
                self._log.info("[POOL] created name=%s max_workers=%s", self._name, self._max_workers)
            return self._executor

    async def run(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Run `fn(*args, **kwargs)` in this pool and await its result. Raises whatever `fn` raises."""
        loop = asyncio.get_running_loop()
        if self._in_flight >= self._max_workers:
            # The one thing that is otherwise invisible: this call has not started yet, and the wait will be
            # charged to it as if the dependency were slow.
            self._log.warning(
                "[POOL] saturated name=%s in_flight=%s/%s; this call waits for a free worker",
                self._name, self._in_flight, self._max_workers,
            )
        self._in_flight += 1
        started = time.perf_counter()
        try:
            # A fresh copy of the caller's context per call, exactly as asyncio.to_thread does it: a plain
            # run_in_executor hands the worker thread an empty context, so every ContextVar the call depends on
            # (the turn's Unique identity, the correlation id, the current span) would read its default instead.
            ctx = contextvars.copy_context()
            return await loop.run_in_executor(self._pool(), functools.partial(ctx.run, fn, *args, **kwargs))
        finally:
            self._in_flight -= 1
            self._log.debug(
                "[POOL] call_finished name=%s duration_ms=%s in_flight=%s/%s",
                self._name, int((time.perf_counter() - started) * 1000), self._in_flight, self._max_workers,
            )

    def shutdown(self, *, wait: bool = False) -> None:
        """Stop the pool. Not needed at exit (the interpreter joins its threads); here for tests and restarts."""
        with self._lock:
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=True)
