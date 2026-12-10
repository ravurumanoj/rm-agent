"""Shared node plumbing: tracing, logging, the Stop check and the node time limit."""

from __future__ import annotations

import asyncio
import functools
import time
from contextlib import nullcontext
from typing import Any, Awaitable, Callable

from app.components.llm_call_context import llm_call
from app.constants import STEP_LABELS
from app.graph.progress import progress_title
from app.graph.step_text import STEP_REASON_FAILED, STEP_REASON_TIMED_OUT, failed_step_text
from app.observability import Attr, SpanKind, SpanName, json_text, record_failure, record_output, start_span
from app.services.unique_cancellation import raise_if_cancelled
from app.services.unique_chat import current_step_logger
from app.services.unique_progress import current_progress
from app.utils.logger import logger
from app.utils.timeouts import current_node_limit, node_timeout_seconds

NodeFn = Callable[[Any], Awaitable[dict[str, Any]]]
StepDescriber = Callable[[dict[str, Any]], str | None]
StepLabeler = Callable[[Any], str | None]
StepFailed = Callable[[dict[str, Any]], bool]
# The update a node continues with when it runs past its time limit: (node input, limit in seconds) -> update.
TimeoutFallback = Callable[[Any, float], dict[str, Any]]


class NodeTimeoutError(TimeoutError):
    """A node with no timeout fallback ran past its limit, so the turn ends with the timeout reply."""

    def __init__(self, node: str, seconds: float, step_text: str | None) -> None:
        super().__init__(f"node {node} took longer than its {seconds:.0f}s limit")
        self.node = node
        self.seconds = seconds
        self.step_text = step_text  # what the node's step showed, for the reply's list of unfinished work


def _step_text(describe: StepDescriber | None, update: dict[str, Any]) -> str | None:
    """Completed-step text from the node's update; a describer bug must never fail the node."""
    if describe is None:
        return None
    try:
        return describe(update)
    except Exception:
        logger.warning("[GRAPH] step_describe_failed", exc_info=True)
        return None


def _step_failed(failed_when: StepFailed | None, update: dict[str, Any]) -> bool:
    """Whether the finished node's step shows as failed; a checker bug must never fail the node."""
    if failed_when is None:
        return False
    try:
        return bool(failed_when(update))
    except Exception:
        logger.warning("[GRAPH] step_failed_check_failed", exc_info=True)
        return False


def _start_text(name: str, label: StepLabeler | None, state: Any) -> str | None:
    """Text the step shows while the node runs: the node's own label when it has one, else its fixed label.

    A labeller bug falls back to the fixed label, and None means this node shows no step at all.
    """
    if label is None:
        return STEP_LABELS.get(name)
    try:
        return label(state)
    except Exception:
        logger.warning("[GRAPH] step_label_failed node=%s", name, exc_info=True)
        return STEP_LABELS.get(name)


def _node_input(state: Any) -> str | None:
    """What the node works on: the RM request, in its resolved form once the orchestrator has set it."""
    if not isinstance(state, dict):
        return None
    return state.get("resolved_query") or state.get("user_message") or None


def _node_span(name: str, state: Any):
    return start_span(
        SpanName.node(name),
        kind=SpanKind.CHAIN,
        attributes={Attr.GRAPH_NODE: name},
        input_value=_node_input(state),
        graph_node=name,
    )


async def _run_within_limit(
    fn: NodeFn, state: Any, name: str, start_text: str | None, on_timeout: TimeoutFallback | None
) -> dict[str, Any]:
    """Run the node within its time limit. Past it: the node's fallback update, or NodeTimeoutError without one."""
    seconds = node_timeout_seconds(name)
    try:
        async with asyncio.timeout(seconds) as limit:
            # Published so a node that waits on the RM can hold its own limit open for that wait (excused_wait).
            limit_token = current_node_limit.set(limit)
            try:
                return await fn(state)
            finally:
                current_node_limit.reset(limit_token)
    except TimeoutError:
        if not limit.expired():
            raise  # raised inside the node, not by its own limit
        if on_timeout is None:
            raise NodeTimeoutError(name, seconds, start_text) from None
        logger.warning("[GRAPH] node_timed_out node=%s limit_s=%s; continuing with its fallback result", name, seconds)
        return on_timeout(state, seconds)


def traced_node(
    name: str,
    describe: StepDescriber | None = None,
    *,
    label: StepLabeler | None = None,
    span: bool = True,
    on_timeout: TimeoutFallback | None = None,
    failed_when: StepFailed | None = None,
) -> Callable[[NodeFn], NodeFn]:
    """Wrap a node in the Stop check, its time limit, a tracing span, a start/failure log line and, when a chat is
    attached, a progress step.

    Before the node starts, the RM's Stop button is checked: if it was pressed, TurnCancelledError ends the turn
    there. The node runs within node_timeout_seconds(name); past it, on_timeout(state, seconds) gives the update to
    continue with, and a node without one raises NodeTimeoutError.
    describe(update) gives the text the step shows once the node has finished, e.g. where the request was routed;
    failed_when(update) shows that finished step as failed, for a node that degraded (an agent that retrieved
    nothing). A node that raises closes its step as failed with a plain reason.
    label(state) gives the text it shows while running, for nodes whose step depends on the state (the stage
    announcement); without it the node's fixed STEP_LABELS entry is used, and a node with neither shows no step.
    The span is a node of the agent graph, with the request as input and the node's update as output. span=False
    leaves it out for nodes with no work of their own or whose agent opens its own span (LLM calls are still
    named after the node).
    """

    def decorator(fn: NodeFn) -> NodeFn:
        @functools.wraps(fn)
        async def wrapper(state: Any) -> dict[str, Any]:
            await raise_if_cancelled(name)  # the RM pressed Stop: end the turn before this node does any work
            started = time.perf_counter()
            start_text = _start_text(name, label, state)
            steps = current_step_logger.get() if start_text else None
            progress = current_progress.get()
            # The progress step is opened inside the span, so the node's latency includes it and nodes add up.
            with _node_span(name, state) if span else nullcontext() as node_span:
                if steps:
                    await steps.start(name, start_text)
                if progress:
                    # Reported on entry: the work before this node is done, and this node's title is what runs now.
                    await progress.show(progress_title(name, state))
                try:
                    with llm_call(name):  # LLM spans inside this node are named after it, e.g. llm.final_agent
                        update = await _run_within_limit(fn, state, name, start_text, on_timeout)
                    if progress:
                        await progress.record(name, update)
                    logger.debug(
                        "[GRAPH] node_completed node=%s duration_ms=%s update_keys=%s",
                        name, int((time.perf_counter() - started) * 1000), sorted(update),
                    )
                    if steps:
                        await steps.finish(
                            name, failed=_step_failed(failed_when, update), text=_step_text(describe, update)
                        )
                    if node_span is not None:
                        record_output(
                            node_span,
                            json_text({key: value for key, value in update.items() if key != "node_trace"}),
                        )
                    return update
                except Exception as exc:
                    timed_out = isinstance(exc, NodeTimeoutError)
                    logger.error(
                        "[GRAPH] node_failed node=%s duration_ms=%s error=%s",
                        name, int((time.perf_counter() - started) * 1000), exc, exc_info=not timed_out,
                    )
                    if node_span is not None:
                        record_failure(
                            node_span, exc, where=f"graph node {name} failed", kind="timeout" if timed_out else None
                        )
                    if steps:
                        reason = STEP_REASON_TIMED_OUT if timed_out else STEP_REASON_FAILED
                        await steps.finish(name, failed=True, text=failed_step_text(name, start_text, reason))
                    raise

        return wrapper

    return decorator
