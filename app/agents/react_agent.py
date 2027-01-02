"""Tool-calling sub-agent: one class configured per domain (portfolio, client interaction) with its own prompt and tools."""

from __future__ import annotations

import time
from dataclasses import replace
from functools import partial
from typing import Any

from langchain_core.tools import BaseTool

from app.agents.agent_result import build_agent_result
from app.agents.base import BaseAgent
from app.agents.formatting import format_client_emails, format_entities, format_metadata_block
from app.agents.orchestrator.context import neutralize_delimiters
from app.components.react import ReActConfig, ReActRunner
from app.components.react.models import ToolCallRecord
from app.components.react.tool_executor import ExecutedCall
from app.components.resilience import AUTH_REQUIRED, connector_not_connected_message
from app.config import settings
from app.constants import (
    AGENT_CLIENT_INTERACTION,
    AGENT_PORTFOLIO,
    AGENT_STATUS_NO_DATA,
    AGENT_STATUS_OK,
    AGENT_TERMINATED_NO_TOOLS,
    AGENT_TO_NODE,
    JSON_AGENT_MAX_STEPS,
)
from app.graph.step_text import retrieved_tokens, volume_phrase
from app.observability import Attr, record_current_retry, start_agent_span, start_tool_span
from app.prompts.react import (
    AGENT_TASK_USER_TEMPLATE,
    CLIENT_EMAILS_BLOCK_TEMPLATE,
    CONVERSATION_BLOCK_TEMPLATE,
    EXTRA_INSTRUCTION_BLOCK_TEMPLATE,
    HANDOFF_BLOCK_TEMPLATE,
    REACT_FORCE_FINAL_MESSAGE,
    SETTLED_BLOCK_TEMPLATE,
)
from app.schemas.agent_io import AgentResult, AgentTask
from app.schemas.hitl import HitlAnswer
from app.services.access_review import make_reviewer
from app.services.json_agent_reducer import reduce_with_json_agent
from app.services.map_reduce import agent_goal, reduce_large_observations
from app.services.observability import agent_span_input, record_agent_result, record_tool_call
from app.services.unique_chat import STEP_COMPLETED, current_step_logger
from app.tools.base import ToolProvider
from app.utils.logger import logger, preview


class ReActAgent(BaseAgent):
    def __init__(self, agent_id: str, system_prompt: str, tool_provider: ToolProvider) -> None:
        super().__init__()
        self.agent_id = agent_id
        self._system_prompt = system_prompt
        self._tool_provider = tool_provider
        self._config = ReActConfig(
            max_iterations=settings.MAX_AGENT_ITERATIONS,
            tool_timeout_seconds=settings.AGENT_TOOL_TIMEOUT_SECONDS,
            max_parallel_tool_calls=settings.AGENT_MAX_PARALLEL_TOOL_CALLS,
            force_final_message=REACT_FORCE_FINAL_MESSAGE,
            max_retries=settings.TOOL_MAX_RETRIES,
            retry_base_delay=settings.TOOL_RETRY_BASE_DELAY,
            retry_max_delay=settings.TOOL_RETRY_MAX_DELAY,
            retry_jitter_ratio=settings.RETRY_JITTER_RATIO,
            retry_on_timeout=settings.TOOL_RETRY_ON_TIMEOUT,
            # Agent-level default; each MCP tool names its own server's breaker (mcp:<server>) in its metadata.
            breaker_key=f"tools:{agent_id}",
            breaker_failure_threshold=settings.CIRCUIT_BREAKER_FAILURE_THRESHOLD,
            breaker_cooldown_seconds=settings.CIRCUIT_BREAKER_COOLDOWN_SECONDS,
            tool_span=start_tool_span,  # one TOOL span per MCP tool call, with the tool's input schema (as the model sees it)
            on_tool_result=record_tool_call,
            on_retry=record_current_retry,  # why an attempt failed, as a retry event on the tool span
        )

    def build_user_prompt(self, task: AgentTask) -> str:
        handoff = (
            HANDOFF_BLOCK_TEMPLATE.format(handoff_context=neutralize_delimiters(task.handoff_context))
            if task.handoff_context
            else ""
        )
        extra = (
            EXTRA_INSTRUCTION_BLOCK_TEMPLATE.format(attempt=task.attempt, extra_instruction=task.extra_instruction)
            if task.extra_instruction
            else ""
        )
        conversation = (
            CONVERSATION_BLOCK_TEMPLATE.format(conversation_summary=neutralize_delimiters(task.conversation_summary))
            if task.conversation_summary
            else ""
        )
        # Client email addresses go only to the agent that searches mailboxes; nobody else needs them.
        emails = (
            CLIENT_EMAILS_BLOCK_TEMPLATE.format(
                client_emails=format_client_emails(task.client_contacts, task.entities.portfolio_ids)
            )
            if self.agent_id == AGENT_CLIENT_INTERACTION
            else ""
        )
        settled = (
            SETTLED_BLOCK_TEMPLATE.format(settled_with_rm=neutralize_delimiters(task.hitl_notes))
            if task.hitl_notes
            else ""
        )
        return AGENT_TASK_USER_TEMPLATE.format(
            objective=task.objective,
            rm_message=neutralize_delimiters(task.rm_message),
            settled_block=settled,
            conversation_block=conversation,
            context_block=format_metadata_block(task.metadata),
            entities_block=format_entities(task.entities),
            client_emails_block=emails,
            handoff_block=handoff,
            extra_instruction_block=extra,
        )

    def _resolve_tools(self, task: AgentTask) -> tuple[list[BaseTool], str, list[ToolCallRecord]]:
        """This run's tools, their guidance for the system prompt, and one failed record per connector that is
        missing or not connected, so the check and the answer tell the RM to connect it."""
        resolved = self._tool_provider.resolve(task)
        records = [
            ToolCallRecord(
                iteration=0,
                tool_name=f"{name} connector" if name else "data connector",
                error=connector_not_connected_message(name),
                error_kind=AUTH_REQUIRED,
                connector=name,
            )
            for name in resolved.missing_connectors
        ]
        return resolved.tools, resolved.guidance, records

    def _run_config(self, task: AgentTask, hitl: list[HitlAnswer], analysis_key: str) -> ReActConfig:
        """Per-run config: both hooks are per-run, one needing this task's goal and one this run's answers."""
        overrides: dict[str, Any] = {}
        if settings.MAP_REDUCE_ENABLED:
            overrides["reduce_observations"] = partial(
                reduce_large_observations,
                llm=self.llm,
                goal=agent_goal(task.objective, task.rm_message),
                context=format_entities(task.entities),
            )
            # JSON_AGENT_ENABLED: the JSON agent takes the portfolio agent's large results in place of map-reduce.
            if self.agent_id == AGENT_PORTFOLIO and getattr(settings, "JSON_AGENT_ENABLED", False):
                overrides["reduce_observations"] = partial(reduce_with_json_agent, task=task, llm=self.llm)
                # Its analysis is the findings, so the agent stops after JSON_AGENT_MAX_STEPS steps (0: no override).
                if JSON_AGENT_MAX_STEPS > 0:
                    overrides["stop_after_step"] = JSON_AGENT_MAX_STEPS
        reviewer = make_reviewer(hitl) if self.agent_id == AGENT_PORTFOLIO else None

        async def on_tool_results(executed: list[ExecutedCall]) -> list[ExecutedCall]:
            steps = current_step_logger.get()
            tokens = retrieved_tokens(item.record for item in executed if item.record is not None)
            if steps and tokens:
                text = f"Received {volume_phrase(tokens)} of information; analysing it for your question"
                if analysis_key not in steps.running():
                    await steps.start(analysis_key, text)
                else:
                    await steps.note(
                        analysis_key, f"Received a further {volume_phrase(tokens)} of information", status=STEP_COMPLETED
                    )
            return await reviewer(executed) if reviewer else executed

        overrides["on_tool_results"] = on_tool_results
        return replace(self._config, **overrides) if overrides else self._config

    async def run(self, task: AgentTask) -> AgentResult:
        label = self.agent_id.upper()
        started = time.perf_counter()
        # Anything settled with the RM mid-run. An agent only ever sees its own task, so this is how a decision
        # taken inside the loop reaches the rest of the turn: on the result.
        hitl: list[HitlAnswer] = []
        analysis_key = f"{self.agent_id}.analysis.{task.stage}.{task.attempt}"
        steps = current_step_logger.get()
        analysis_failed = True
        user_prompt = self.build_user_prompt(task)
        logger.debug(
            "[%s] run_input attempt=%s portfolio_ids=%s objective=%s user_prompt=%s",
            label, task.attempt, task.entities.portfolio_ids, preview(task.objective), preview(user_prompt),
        )
        with start_agent_span(
            self.agent_id,
            input_value=agent_span_input(task),
            graph_node=AGENT_TO_NODE.get(self.agent_id, self.agent_id),
            attributes={"app.agent.attempt": task.attempt, Attr.GRAPH_STAGE: task.stage},
        ) as span:
            try:
                tools, guidance, connector_records = self._resolve_tools(task)
                if not tools:
                    # Nothing to call: every connector this agent needs is missing or not connected for the user.
                    result = build_agent_result(
                        task, records=connector_records, summary="", terminated_reason=AGENT_TERMINATED_NO_TOOLS,
                        error=None if connector_records else "No tools are available to this agent.",
                    )
                    record_agent_result(span, result)
                    logger.warning(
                        "[%s] run_skipped reason=no_tools missing_connectors=%s",
                        label, [record.connector for record in connector_records],
                    )
                    return result
                # Not formatted: the step limit is a backstop for a loop that misbehaves, not something the agent
                # is told it may spend. It decides when to stop from the results in hand (app/prompts/react.py).
                system_prompt = self._system_prompt
                if guidance:
                    system_prompt = f"{system_prompt}\n\n{guidance}"
                runner = ReActRunner(
                    self.llm,
                    tools,
                    system_prompt=system_prompt,
                    config=self._run_config(task, hitl, analysis_key),
                )
                outcome = await runner.run(user_prompt)
                analysis_failed = bool(outcome.error)
            except Exception as exc:  # an agent crash degrades to an error result instead of aborting the graph
                logger.exception(
                    "[%s] run_crashed attempt=%s duration_ms=%s objective=%s",
                    label, task.attempt, int((time.perf_counter() - started) * 1000), preview(task.objective),
                )
                result = build_agent_result(
                    task, records=[], summary="", terminated_reason="crashed", error=f"{type(exc).__name__}: {exc}"
                )
                result.hitl = hitl  # a crash after the RM answered must not lose what they decided
                record_agent_result(span, result, exc=exc)
                return result
            finally:
                if steps and analysis_key in steps.running():
                    await steps.finish(
                        analysis_key,
                        failed=analysis_failed,
                        text="Analysis couldn't be completed" if analysis_failed else "Completed analysing the retrieved information",
                    )

            result = build_agent_result(
                task,
                records=[*connector_records, *outcome.records],
                summary=outcome.final_text,
                terminated_reason=outcome.terminated_reason,
                steps=outcome.steps,
                iterations=outcome.iterations,
                error=outcome.error,
            )
            result.hitl = hitl
            result.available_tools = [tool.name for tool in tools]
            record_agent_result(span, result, tool_latency_ms=outcome.tool_latency_ms)

        failed = [record.tool_name for record in result.tool_calls if not record.succeeded]
        healthy = result.status in (AGENT_STATUS_OK, AGENT_STATUS_NO_DATA) and not result.error
        (logger.info if healthy else logger.warning)(
            "[%s] run_completed status=%s attempt=%s duration_ms=%s iterations=%s terminated=%s tools=%s "
            "failed_tools=%s map_reduced=%s sources=%s error=%s summary=%s",
            label, result.status, task.attempt, int((time.perf_counter() - started) * 1000), result.iterations,
            result.terminated_reason, [record.tool_name for record in result.tool_calls], failed,
            sum(record.map_reduced for record in result.tool_calls), len(result.sources),
            preview(result.error or ""), preview(result.summary),
        )
        return result
