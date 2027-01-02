"""Generic bounded ReAct loop: reason, call tools in parallel, observe, repeat.

Usage:
    runner = ReActRunner(llm, tools, system_prompt="...", config=ReActConfig(max_iterations=4))
    outcome = await runner.run("user task")
`llm` needs `bind_tools(tools)` and `ainvoke(messages)` (any LangChain chat model).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool

from app.components.llm_call_context import llm_call
from app.components.messages import extract_text
from app.components.react.models import (
    TERMINATED_FINAL_ANSWER,
    TERMINATED_LLM_ERROR,
    TERMINATED_MAX_ITERATIONS,
    TERMINATED_REPEATED_CALLS,
    TERMINATED_SINGLE_STEP,
    ReActConfig,
    ReActOutcome,
    ReActStep,
)
from app.components.react.tool_executor import ExecutedCall, execute_tool_calls
from app.components.text_preview import preview
from app.components.react.tool_executor import _signature

log = logging.getLogger(__name__)


class ReActRunner:
    def __init__(self, llm: Any, tools: list[BaseTool], *, system_prompt: str, config: ReActConfig | None = None) -> None:
        self._config = config or ReActConfig()
        self._llm = llm.bind_tools(tools)
        self._tool_map = {tool.name: tool for tool in tools}
        self._system_prompt = system_prompt

    async def run(self, user_prompt: str) -> ReActOutcome:
        messages: list[BaseMessage] = [SystemMessage(content=self._system_prompt), HumanMessage(content=user_prompt)]
        outcome = ReActOutcome(terminated_reason=TERMINATED_MAX_ITERATIONS)
        seen: set[str] = set()
        failed: set[str] = set()
        observations: list[ExecutedCall] = []
        positions: list[int] = []  # index in `messages` of each observation's ToolMessage
        log.debug("[REACT] start tools=%s max_iterations=%s", sorted(self._tool_map), self._config.max_iterations)

        for iteration in range(1, max(1, self._config.max_iterations) + 1):
            try:
                with llm_call(f"step_{iteration}"):  # llm.portfolio_agent.step_1, step_2, ...
                    ai = await self._llm.ainvoke(messages)
            except Exception as exc:
                log.warning("[REACT] llm_failed iteration=%s error=%s: %s; stopping the loop", iteration, type(exc).__name__, exc)
                # With the type, so an exception without a message (e.g. TimeoutError()) still reads as an error.
                outcome.error, outcome.terminated_reason = f"{type(exc).__name__}: {exc}", TERMINATED_LLM_ERROR
                return outcome

            outcome.iterations = iteration
            thought = extract_text(ai.content).strip()
            calls = list(getattr(ai, "tool_calls", None) or [])
            if not calls:
                log.debug("[REACT] final_answer iteration=%s answer=%s", iteration, preview(thought))
                outcome.final_text, outcome.terminated_reason = thought, TERMINATED_FINAL_ANSWER
                return outcome

            log.debug(
                "[REACT] step iteration=%s tool_calls=%s thought=%s",
                iteration, [str(c.get("name") or "") for c in calls], preview(thought),
            )
            outcome.steps.append(
                ReActStep(iteration=iteration, thought=thought, tool_names=[str(c.get("name") or "") for c in calls])
            )
            messages.append(ai)
            tools_started = time.perf_counter()
            executed = await execute_tool_calls(
                calls, self._tool_map, iteration=iteration, seen_signatures=seen, failed_signatures=failed, config=self._config
            )
            # Update failed_signatures with any new failures
            for item in executed:
                if item.record is not None and item.record.error:
                    signature = _signature(item.record.tool_name, item.record.arguments)
                    failed.add(signature)
                elif item.record is not None:  # a retry that worked: later identical calls are duplicates again
                    failed.discard(_signature(item.record.tool_name, item.record.arguments))
            outcome.tool_latency_ms += int((time.perf_counter() - tools_started) * 1000)
            if self._config.on_tool_results is not None:
                # Before any condensing, so the hook still sees what the source actually returned.
                executed = await self._config.on_tool_results(executed)
            if self._config.reduce_observations is not None:
                # Check all results before the next reasoning call, not after its final summary.
                conversation_chars = sum(len(extract_text(message.content)) for message in messages) - sum(
                    len(item.observation) for item in observations
                )
                previous_count = len(observations)
                observations = await self._config.reduce_observations([*observations, *executed], conversation_chars)
                # By position, not tool_call_id: ids can repeat (the Unique client falls back to call_<tool name>).
                for position, item in zip(positions, observations[:previous_count]):
                    messages[position] = ToolMessage(content=item.observation, tool_call_id=item.call_id)
                executed = observations[previous_count:]
            else:
                observations.extend(executed)
            for item in executed:
                positions.append(len(messages))
                messages.append(ToolMessage(content=item.observation, tool_call_id=item.call_id))
            outcome.records = [item.record for item in observations if item.record is not None]
            if self._config.stop_after_step and iteration >= self._config.stop_after_step:
                # The results are the answer (a hook condensed them into one), so there is nothing to reason about
                # and nothing to summarise: they are the final text, and no further LLM call is made.
                outcome.terminated_reason = TERMINATED_SINGLE_STEP
                outcome.final_text = "\n\n".join(
                    record.output.content for record in outcome.records if record.output is not None
                )
                log.info(
                    "[REACT] stopped_after_step step=%s tool_calls=%s chars=%s; its results are the final answer",
                    iteration, len(outcome.records), len(outcome.final_text),
                )
                return outcome
            # Every call repeated an earlier one, so another step cannot bring new data.
            if all(item.record is None for item in executed):
                log.warning("[REACT] repeated_calls_only iteration=%s; stopping and forcing the final summary", iteration)
                outcome.terminated_reason = TERMINATED_REPEATED_CALLS
                break

        try:
            with llm_call("forced_summary"):
                final = await self._llm.ainvoke([*messages, HumanMessage(content=self._config.force_final_message)])
            outcome.final_text = extract_text(final.content).strip()
            log.warning(
                "[REACT] loop_stopped reason=%s iterations=%s tool_calls=%s; forced a final summary answer=%s",
                outcome.terminated_reason, outcome.iterations, len(outcome.records), preview(outcome.final_text),
            )
        except Exception as exc:
            log.warning("[REACT] forced_summary_failed iterations=%s error=%s: %s", outcome.iterations, type(exc).__name__, exc)
            outcome.error, outcome.terminated_reason = f"{type(exc).__name__}: {exc}", TERMINATED_LLM_ERROR
        return outcome
