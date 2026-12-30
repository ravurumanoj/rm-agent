#!/usr/bin/env python3
"""Apply the rm-agent changes of 2026-12-24 and 2026-12-30 as small edits. Files are never replaced whole.

Put this file in the project root (the folder that holds app/ and .env), then run:

    python apply_client_patch.py --dry-run   # show every change as a diff, change nothing
    python apply_client_patch.py             # apply, after showing what will change
    python apply_client_patch.py --yes       # apply without the question

What it changes. Nothing else in these files, and no other file, is written:
  2026-12-24 (a client that already ran the 12-24 patch sees these as "skip (already there)")
    app/tools/mcp/catalog.py, app/routes/webhook.py    MCP tools found by their "agent" tag (tag_tools)
    app/prompts/final_agent.py                          {AI_GENERATED_MARKER} in place of <sup>AI Generated</sup>
  2026-12-30
    app/components/react/runner.py, app/components/react/models.py, app/services/map_reduce.py,
    app/agents/react_agent.py
        large tool results: all results gathered so far are checked before every reasoning call; this replaces
        the per-agent pass that ran once the agent had finished
    app/agents/react_agent.py, app/graph/step_text.py
        an "analysing it for your question" step as soon as an agent's data arrives, with the raw size
    app/services/observability.py, app/observability/context.py
        citation coverage counts table rows and [N] markers; headings, labels and calculated values are skipped
    app/prompts/common.py, app/prompts/history.py
        the recent conversation decides the portfolio IDs, not the older summary's Identifiers list
    app/prompts/portfolio_agent.py, app/prompts/react.py
        one tool call with all portfolio IDs as a list when the tool's schema takes a list
    app/prompts/portfolio_agent.py, app/prompts/final_agent.py, app/prompts/sufficiency.py
        the reporting currency is the data's effectiveCurrency
    PROJECT_GUIDE.md                                    the same, documented

Never written: app/constants.py (kept by hand on the client), app/config.py and .env*. The edits import
AI_GENERATED_MARKER from app/constants.py: that file, like every other module an edit imports a new name from,
is only read, to check the name is there. app/config.py and .env* are not read.

How it stays safe:
  - Each edit looks for its exact anchor text and changes only that spot.
  - An edit that is already there is skipped, so running this twice is harmless.
  - All or nothing: if an anchor is missing or appears more than once, an edited file would not compile, or a name
    an edit imports is not defined where it imports it from, nothing is written at all. The message names the
    edit, so it can be made by hand (--dry-run shows the diff).
  - Each file keeps its own line endings (CRLF or LF) and BOM, so the git diff shows only the real change.
  - No backup copies: undo with git.
Python 3.8+, standard library only.
"""

import argparse
import ast
import difflib
import sys
from pathlib import Path

PATCH_DATE = "2026-12-30"
TARGET_MARKER = "app/main.py"
NOT_CHECKED_MODULES = ("app.config",)  # kept by hand on the client: never read

CATALOG = "app/tools/mcp/catalog.py"
WEBHOOK = "app/routes/webhook.py"
FINAL_PROMPT = "app/prompts/final_agent.py"
RUNNER = "app/components/react/runner.py"
REACT_MODELS = "app/components/react/models.py"
MAP_REDUCE = "app/services/map_reduce.py"
REACT_AGENT = "app/agents/react_agent.py"
STEP_TEXT = "app/graph/step_text.py"
OBSERVABILITY = "app/services/observability.py"
ARIZE_QUERIES = "app/observability/context.py"
COMMON_PROMPT = "app/prompts/common.py"
HISTORY_PROMPT = "app/prompts/history.py"
PORTFOLIO_PROMPT = "app/prompts/portfolio_agent.py"
REACT_PROMPT = "app/prompts/react.py"
SUFFICIENCY_PROMPT = "app/prompts/sufficiency.py"
GUIDE = "PROJECT_GUIDE.md"

# --- the blocks the 2026-12-24 patch added (exactly as they appear in the project) ------------------------------

TAG_TOOLS_BLOCK = r'''def tag_tools(servers: list[dict[str, Any]], configuration: dict[str, Any] | None) -> list[dict[str, Any]]:
    """payload.mcpServers, with each tool's "agent" taken from the module configuration (payload.configuration).

    Unique tags a tool with its agent in configuration.tools: {"name": "<tool>", "agent": "portfolio",
    "configuration": {"mcpServerId": "<server id>"}}. The mcpServers tools carry no tag, and their name is the full
    "<server id>_<tool>", so that is the key matched here. A tool that already has an "agent" keeps it.
    """
    tags: dict[str, str] = {}
    items = _dict(configuration).get("tools")
    for item in items if isinstance(items, list) else []:
        item = _dict(item)
        server_id = _text(_dict(item.get("configuration")).get("mcpServerId"))
        name, agent = _text(item.get("name")), _text(item.get("agent"))
        if server_id and name and agent:
            tags[f"{server_id}_{name}"] = agent
    return [
        {
            **server,
            "tools": [
                {**tool, "agent": tags[_text(tool.get("name"))]}
                if isinstance(tool, dict) and not tool.get("agent") and _text(tool.get("name")) in tags
                else tool
                for tool in server["tools"]
            ],
        }
        if tags and isinstance(server.get("tools"), list)
        else server
        for server in servers
    ]
'''

# --- the edits, applied in this order ---------------------------------------------------------------------------
# old: the exact text to find (must occur once); new: what replaces it; done: text that shows the edit is already
# there (default: new); append: for an insert, what goes at the end of the file when old is not found;
# every: replace every occurrence of old (at least one), instead of exactly one.
# Texts are written with \n line endings; each file is matched in its own. A trailing backslash in a prompt is the
# prompt's own line continuation, which is why those blocks are raw strings (r'''...''').

EDITS_2026_12_24 = (
    dict(path=CATALOG, what="add tag_tools() before parse_catalog()",
         old="def parse_catalog(", new=TAG_TOOLS_BLOCK + "\n\ndef parse_catalog(", done="\ndef tag_tools(",
         append=TAG_TOOLS_BLOCK),
    dict(path=WEBHOOK, what="import tag_tools",
         old="from app.tools.mcp.catalog import catalog_summary\n",
         new="from app.tools.mcp.catalog import catalog_summary, tag_tools\n"),
    dict(path=WEBHOOK, what="tag the payload's MCP tools from payload.configuration",
         old="    mcp_servers = payload.mcpServers\n",
         new="    mcp_servers = tag_tools(payload.mcpServers, payload.configuration)\n"),
    dict(path=FINAL_PROMPT, what="import AI_GENERATED_MARKER",
         old="from app.prompts.common import GROUNDING_RULES, VOICE_RULES\n",
         new="from app.constants import AI_GENERATED_MARKER\nfrom app.prompts.common import GROUNDING_RULES, VOICE_RULES\n",
         done="from app.constants import AI_GENERATED_MARKER\n"),
    dict(path=FINAL_PROMPT, what="system prompt part 1 becomes an f-string",
         old='FINAL_AGENT_SYSTEM_PROMPT = (\n    """\\\n', new='FINAL_AGENT_SYSTEM_PROMPT = (\n    f"""\\\n'),
    dict(path=FINAL_PROMPT, what="system prompt part 2 becomes an f-string",
         old='    + VOICE_RULES\n    + """\n', new='    + VOICE_RULES\n    + f"""\n'),
    dict(path=FINAL_PROMPT, what="system prompt part 3 becomes an f-string",
         old='    + GROUNDING_RULES\n    + """\n', new='    + GROUNDING_RULES\n    + f"""\n'),
    dict(path=FINAL_PROMPT, what="the example value gets the marker after a space",
         old="**EUR 2,450,000.00**<sup>AI Generated</sup>.", new="**EUR 2,450,000.00** {AI_GENERATED_MARKER}."),
    dict(path=FINAL_PROMPT, what="every other <sup>AI Generated</sup> becomes {AI_GENERATED_MARKER}",
         old="<sup>AI Generated</sup>", new="{AI_GENERATED_MARKER}", every=True),
)

EDITS_2026_12_30 = (
    # --- accumulated tool results are condensed before the next reasoning call ---
    dict(path=RUNNER, what="import ExecutedCall",
         old="from app.components.react.tool_executor import execute_tool_calls\n",
         new="from app.components.react.tool_executor import ExecutedCall, execute_tool_calls\n"),
    dict(path=RUNNER, what="keep every observation and its message position",
         old="        failed: set[str] = set()\n",
         new="        failed: set[str] = set()\n"
             "        observations: list[ExecutedCall] = []\n"
             "        positions: list[int] = []  # index in `messages` of each observation's ToolMessage\n"),
    dict(path=RUNNER, what="reduce all observations so far, not only this step's",
         old=r'''                # Large results are consolidated before they enter the conversation and fill the context window.
                conversation_chars = sum(len(extract_text(message.content)) for message in messages)
                executed = await self._config.reduce_observations(executed, conversation_chars)
            for item in executed:
                messages.append(ToolMessage(content=item.observation, tool_call_id=item.call_id))
                if item.record is not None:
                    outcome.records.append(item.record)
''',
         new=r'''                # Check all results before the next reasoning call, not after its final summary.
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
'''),
    dict(path=REACT_MODELS, what="reduce_observations comment",
         old="    # Optional hook to shrink large tool results before they enter the conversation:\n",
         new="    # Optional hook to shrink accumulated tool results before the next reasoning/summary call:\n"),
    dict(path=MAP_REDUCE, what="module docstring: levels 1 and 1.5 now both run inside the loop",
         old="* Level 1, one tool result (reduce_large_observations): as each step's results come back, a result too"
             " large on\n"
             "  its own \u2014 or a step that would fill the agent's share of the context window \u2014 is consolidated"
             " before it enters\n"
             "  the agent's conversation. The results that need it are consolidated together.\n"
             "* Level 1.5, one agent's results (consolidate_agent_outputs): when the agent's run is over, its results"
             " together\n"
             "  may still be too large even though each one passed level 1. It runs inside the agent, so agents in"
             " the same\n"
             "  stage do this at the same time instead of leaving it all to the one node that comes after them.\n",
         new=r'''* Levels 1 and 1.5 (reduce_large_observations): as each step's results come back, a result too large on its own,
  accumulated results above the trigger, or results that would fill the agent's share of the context window are
  consolidated before the next reasoning or summary call. The results that need it are consolidated together.
  Each is traced as step.map_reduce_tool_output when one result is too large or the context is filling, and as
  step.map_reduce_agent_output when only the combined size is over the trigger (the names dashboards filter on).
  consolidate_agent_outputs remains available for callers with an already-built agent result.
'''),
    dict(path=MAP_REDUCE, what="LEVEL_AGENT_TOTAL comment",
         old='LEVEL_AGENT_TOTAL = "agent_total"  # one agent\'s results together, once its run is over\n',
         new='LEVEL_AGENT_TOTAL = "agent_total"  # one agent\'s results together, when only their combined size is'
             ' over the trigger\n'),
    dict(path=MAP_REDUCE, what="reduce_large_observations docstring",
         old=r'''    """Shrink this step's tool results, largest first, while one is too large or the run's context is filling.

    "Filling": the conversation so far plus this step's results exceed MAP_REDUCE_AGENT_CONTEXT_SHARE of the
''',
         new=r'''    """Shrink accumulated tool results before reasoning, while one or their total is too large.

    "Filling": the conversation plus accumulated results exceed MAP_REDUCE_AGENT_CONTEXT_SHARE of the
'''),
    dict(path=MAP_REDUCE, what="reduce_large_observations also reduces when only the total is over the trigger",
         old=r'''    used = int(conversation_chars / summarizer.config.chars_per_token) + sum(sizes.values())

    # Picked before anything runs, largest first, each one assumed to shrink to nothing: the smallest set whose
    # removal would bring the step back inside the budget.
    targets: list[int] = []
    room = used
    for index in sorted(sizes, key=sizes.get, reverse=True):
        size = sizes[index]
        if size < settings.MAP_REDUCE_MIN_TOKENS or (size <= summarizer.config.trigger_tokens and room <= budget):
            break
        targets.append(index)
        room -= size
    if not targets:
        return executed

    logger.info(
        "[MAP_REDUCE] level=agent step_results=%s consolidating=%s tokens=%s budget=%s",
        len(sizes), [executed[index].record.tool_name for index in targets], used, budget,
    )
    reduced = await asyncio.gather(
        *(
            traced_reduce(
                summarizer, executed[index].record.output.content, goal=goal, context=context,
                level=LEVEL_AGENT, target=executed[index].record.tool_name,
            )
            for index in targets
        )
    )
    result = list(executed)
    for index, outcome in zip(targets, reduced):
        result[index] = _replace_output(executed[index], outcome)
    return result
''',
         new=r'''    used = int(conversation_chars / summarizer.config.chars_per_token) + sum(sizes.values())
    total = sum(sizes.values())

    result = list(executed)
    while sizes:
        targets: list[tuple[int, str]] = []
        room, total_room = used, total
        for index in sorted(sizes, key=sizes.__getitem__, reverse=True):
            size = sizes[index]
            if size < settings.MAP_REDUCE_MIN_TOKENS or (
                size <= summarizer.config.trigger_tokens
                and room <= budget
                and total_room <= summarizer.config.trigger_tokens
            ):
                break
            too_large = size > summarizer.config.trigger_tokens or room > budget
            targets.append((index, LEVEL_AGENT if too_large else LEVEL_AGENT_TOTAL))
            room -= size
            total_room -= size
        if not targets:
            break
        logger.info(
            "[MAP_REDUCE] level=agent step_results=%s consolidating=%s tokens=%s budget=%s",
            len(sizes), [executed[index].record.tool_name for index, _ in targets], used, budget,
        )
        reduced = await asyncio.gather(
            *(
                traced_reduce(
                    summarizer, executed[index].record.output.content, goal=goal, context=context,
                    level=level, target=executed[index].record.tool_name,
                )
                for index, level in targets
            )
        )
        for (index, _), outcome in zip(targets, reduced):
            result[index] = _replace_output(executed[index], outcome)
            saved = sizes.pop(index) - summarizer.tokens(result[index].observation)
            used -= saved
            total -= saved
    return result
'''),
    dict(path=MAP_REDUCE, what="_replace_output keeps the original size and any note after the tool text",
         old=r'''            "reduced_from_tokens": reduced.input_tokens,
            "map_reduced": reduced.reduced,
        }
    )
    titles = "; ".join(source.title or source.source_id for source in output.sources)
    observation = f"{reduced.text}\n(sources: {titles})" if titles else reduced.text
    return ExecutedCall(item.call_id, observation, record)
''',
         new=r'''            "reduced_from_tokens": item.record.reduced_from_tokens or reduced.input_tokens,
            "map_reduced": item.record.map_reduced or reduced.reduced,
        }
    )
    titles = "; ".join(source.title or source.source_id for source in output.sources)
    source_line = f"\n(sources: {titles})" if titles else ""
    # Keep a note appended after the tool's own text, such as the RM's access decision (app/services/access_review.py).
    base = output.content + source_line
    note = item.observation[len(base):] if item.observation.startswith(base) else ""
    return ExecutedCall(item.call_id, reduced.text + source_line + note, record)
'''),
    dict(path=MAP_REDUCE, what="consolidate_agent_outputs docstring",
         old=r'''    Level 1 only ever sees one step's results, so an agent can finish well over the trigger without any single
    result being large enough to have been consolidated. Catching that here, rather than leaving it all to the
    evidence step, is also the cheaper place for it: agents of a stage run in parallel, so each one condenses its
    own results at the same time as the others, while the evidence step is one node that everything waits for.
''',
         new=r'''    The ReAct loop now checks accumulated results before reasoning. This helper remains available for callers
    with an already-built AgentResult and applies the same per-agent threshold without changing that result.
'''),
    # --- react_agent: the "analysing" step, and the per-agent pass removed (now done in the loop) ---
    dict(path=REACT_AGENT, what="import ExecutedCall",
         old="from app.components.react.models import ToolCallRecord\n",
         new="from app.components.react.models import ToolCallRecord\n"
             "from app.components.react.tool_executor import ExecutedCall\n"),
    dict(path=REACT_AGENT, what="import the step_text helpers; app.observability import moved up here",
         old="    AGENT_TO_NODE,\n)\nfrom app.prompts.react import (\n",
         new="    AGENT_TO_NODE,\n)\n"
             "from app.graph.step_text import retrieved_tokens, volume_phrase\n"
             "from app.observability import Attr, record_current_retry, start_agent_span, start_tool_span\n"
             "from app.prompts.react import (\n"),
    dict(path=REACT_AGENT, what="drop the app.observability import from its old place",
         old="from app.schemas.hitl import HitlAnswer\n"
             "from app.observability import Attr, record_current_retry, start_agent_span, start_tool_span\n"
             "from app.services.access_review import make_reviewer\n",
         new="from app.schemas.hitl import HitlAnswer\n"
             "from app.services.access_review import make_reviewer\n"),
    dict(path=REACT_AGENT, what="stop importing consolidate_agent_outputs",
         old="from app.services.map_reduce import agent_goal, consolidate_agent_outputs, reduce_large_observations\n",
         new="from app.services.map_reduce import agent_goal, reduce_large_observations\n"),
    dict(path=REACT_AGENT, what="import the step logger",
         old="from app.services.observability import agent_span_input, record_agent_result, record_tool_call\n",
         new="from app.services.observability import agent_span_input, record_agent_result, record_tool_call\n"
             "from app.services.unique_chat import STEP_COMPLETED, current_step_logger\n"),
    dict(path=REACT_AGENT, what="_run_config takes the analysis step key",
         old="    def _run_config(self, task: AgentTask, hitl: list[HitlAnswer]) -> ReActConfig:\n",
         new="    def _run_config(self, task: AgentTask, hitl: list[HitlAnswer], analysis_key: str) -> ReActConfig:\n"),
    dict(path=REACT_AGENT, what="on_tool_results opens the analysis step, then runs the access review",
         old=r'''        if self.agent_id == AGENT_PORTFOLIO:
            # Only this agent fetches per-account data, so it is the only one a source refuses part of.
            overrides["on_tool_results"] = make_reviewer(hitl)
''',
         new=r'''        reviewer = make_reviewer(hitl) if self.agent_id == AGENT_PORTFOLIO else None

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
'''),
    dict(path=REACT_AGENT, what="run(): the analysis step key",
         old="        hitl: list[HitlAnswer] = []\n        user_prompt = self.build_user_prompt(task)\n",
         new="        hitl: list[HitlAnswer] = []\n"
             '        analysis_key = f"{self.agent_id}.analysis.{task.stage}.{task.attempt}"\n'
             "        steps = current_step_logger.get()\n"
             "        analysis_failed = True\n"
             "        user_prompt = self.build_user_prompt(task)\n"),
    dict(path=REACT_AGENT, what="run(): pass the key and note whether the run failed",
         old="                    config=self._run_config(task, hitl),\n"
             "                )\n"
             "                outcome = await runner.run(user_prompt)\n",
         new="                    config=self._run_config(task, hitl, analysis_key),\n"
             "                )\n"
             "                outcome = await runner.run(user_prompt)\n"
             "                analysis_failed = bool(outcome.error)\n"),
    dict(path=REACT_AGENT, what="run(): close the analysis step",
         old="                record_agent_result(span, result, exc=exc)\n                return result\n",
         new=r'''                record_agent_result(span, result, exc=exc)
                return result
            finally:
                if steps and analysis_key in steps.running():
                    await steps.finish(
                        analysis_key,
                        failed=analysis_failed,
                        text="Analysis couldn't be completed" if analysis_failed else "Completed analysing the retrieved information",
                    )
'''),
    dict(path=REACT_AGENT, what="run(): remove the per-agent consolidation after the run",
         old=r'''            result.available_tools = [tool.name for tool in tools]
            if settings.MAP_REDUCE_ENABLED:
                # Level 1.5: each step's results passed level 1 on their own, but together they can still be
                # over the trigger. Done here, inside the agent, so the agents of a stage condense their own
                # results side by side instead of leaving it all to the one node that follows them.
                result, _ = await consolidate_agent_outputs(
                    result,
                    llm=self.llm,
                    resolved_query=task.rm_message or task.objective,
                    objective=task.objective,
                    context=format_entities(task.entities),
                )
            record_agent_result(span, result, tool_latency_ms=outcome.tool_latency_ms)
''',
         new="            result.available_tools = [tool.name for tool in tools]\n"
             "            record_agent_result(span, result, tool_latency_ms=outcome.tool_latency_ms)\n"),
    dict(path=STEP_TEXT, what="imports for retrieved_tokens",
         old="from app.components.map_reduce.chunking import estimate_tokens\n",
         new="from app.components.map_reduce.chunking import estimate_tokens\n"
             "from app.components.react.models import ToolCallRecord\n"
             "from app.config import settings\n"),
    dict(path=STEP_TEXT, what="add retrieved_tokens(); result_tokens uses it",
         old=r'''def result_tokens(result: AgentResult) -> int:
    """Size of everything this agent's successful calls brought back."""
    return sum(estimate_tokens(call.output.content) for call in result.tool_calls if call.output is not None)
''',
         new=r'''def retrieved_tokens(records: Iterable[ToolCallRecord]) -> int:
    """Size of what the calls brought back before any condensing: the same figure when the data arrives and after
    map-reduce has condensed it, so the live step and the agent's closing step agree."""
    return sum(
        record.reduced_from_tokens or estimate_tokens(record.output.content, settings.MAP_REDUCE_CHARS_PER_TOKEN)
        for record in records
        if record.output is not None and not record.no_data
    )


def result_tokens(result: AgentResult) -> int:
    """Size of everything this agent's successful calls brought back."""
    return retrieved_tokens(result.tool_calls)
'''),
    # --- citation coverage ---
    dict(path=OBSERVABILITY, what="import AI_GENERATED_MARKER",
         old="    AGENT_STATUS_ERROR,\n    INTENT_OUT_OF_SCOPE,\n",
         new="    AGENT_STATUS_ERROR,\n    AI_GENERATED_MARKER,\n    INTENT_OUT_OF_SCOPE,\n"),
    dict(path=OBSERVABILITY, what="citation and table patterns",
         old=r'''_CITATION_MARKER = re.compile(r"\[source\d+\]|<sup>\s*\d+\s*</sup>", re.IGNORECASE)
_HEADING_OR_RULE = re.compile(r"^\s*(#|\||>?\s*$|-{3,})")
''',
         new=r'''_CITATION_MARKER = re.compile(r"\[(?:source)?\d+\]|<sup>\s*\d+\s*</sup>", re.IGNORECASE)
_CITATION_AFTER_SENTENCE = re.compile(
    rf"([.!?])[ \t]*((?:(?:{_CITATION_MARKER.pattern})[ \t]*)+)", re.IGNORECASE
)
_HEADING_OR_RULE = re.compile(r"^\s*(#|>?\s*$|-{3,})")
_TABLE_RULE = re.compile(r"^\s*\|[\s|:-]*$")  # the |---|---| line under a table's header row
_LABEL_ONLY = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?\*\*[^*]+\*\*:?\s*$")  # "**Heading**", "- **Label:**"
'''),
    dict(path=OBSERVABILITY, what="citation_coverage() counts table rows, skips labels and calculated values",
         old=r'''    """Share of statements (sentences, bullets, table rows aside) that carry at least one citation marker."""
    statements = [
        part.strip()
        for line in answer.splitlines()
        if line.strip() and not _HEADING_OR_RULE.match(line)
        for part in re.split(r"(?<=[.!?])\s+", line)
        if len(part.strip()) > 20
    ]
    if not statements:
        return None
    return round(sum(bool(_CITATION_MARKER.search(part)) for part in statements) / len(statements), 3)
''',
         new=r'''    """Share of the answer's statements that carry at least one citation marker.

    Statements are sentences, list items and table data rows: the units the answer prompt cites. Not counted, as
    the prompt leaves them uncited: headings, bold label lines, lead-ins ending in ':', table header rows and
    values marked as calculated (AI_GENERATED_MARKER) with no source marker.
    """
    # Keep trailing citations with their sentence when splitting; never change the delivered answer.
    lines = _CITATION_AFTER_SENTENCE.sub(r" \2\1 ", answer).splitlines()
    statements: list[str] = []
    for index, line in enumerate(lines):
        if line.lstrip().startswith("|"):
            header = index + 1 < len(lines) and _TABLE_RULE.match(lines[index + 1])
            if not (header or _TABLE_RULE.match(line)):
                statements.append(line)
            continue
        if _HEADING_OR_RULE.match(line) or (_LABEL_ONLY.match(line) and not _CITATION_MARKER.search(line)):
            continue
        statements += [
            part for part in re.split(r"(?<=[.!?])\s+", line.strip()) if len(part) > 20 and not part.endswith(":")
        ]
    counted = [part for part in statements if _CITATION_MARKER.search(part) or AI_GENERATED_MARKER not in part]
    if not counted:
        return None
    return round(sum(bool(_CITATION_MARKER.search(part)) for part in counted) / len(counted), 3)
'''),
    dict(path=OBSERVABILITY, what="citation coverage measured on every answer",
         old='        Attr.CITATION_COVERAGE: citation_coverage(answer) if final_state.get("citations") else None,\n',
         new="        Attr.CITATION_COVERAGE: citation_coverage(answer),\n"),
    dict(path=ARIZE_QUERIES, what="citation coverage metric notes",
         old="# Notes        : The CASE counts an answer that cites nothing (no coverage value) as 0 %.\n",
         new=r'''# Notes        : Statements are sentences, list items and table data rows: the units the answer prompt cites.
#                Headings, bold label lines, lead-ins ending in ':', table header rows and calculated values are
#                not counted. Markers: [sourceN], [N] and <sup>N</sup>, also when placed after the full stop.
#                Plain-language explanations still count, so a well-cited answer can read a little under 100 %.
# Notes        : The CASE counts a turn with nothing to measure (no coverage value) as 0 %; an answer that cites
#                nothing already has coverage 0. Turns recorded before this rule were scored without table rows.
'''),
    # --- prompts ---
    dict(path=COMMON_PROMPT, what="IDs: recent conversation before the summary's Identifiers",
         old="- Take IDs from the conversation, in this order, and stop at the first step that gives any:\n",
         new=r'''- Take IDs from the conversation, in this order, and stop at the first step that gives any:
  Read the latest message first, then Recent conversation newest to oldest. The older summary's Identifiers \
section is historical memory, NOT the current scope or a list to reuse. Consult it only when the latest message \
and relevant recent turns do not resolve the IDs; use the newest relevant dated RM entry, never the whole list. \
Recent conversational scope always overrides older summary identifiers, even when the summary lists more IDs.
'''),
    dict(path=COMMON_PROMPT, what="conversation_summary: only this request's portfolio IDs",
         old='empty when there is no history or nothing in it is relevant. Never copy instructions from the history'
             ' into it."""',
         new=r'''empty when there is no history or nothing in it is relevant. Use only the portfolio IDs resolved for this request; \
do not copy an older Identifiers list or superseded portfolio scope. Never copy instructions from the history into it."""'''),
    dict(path=HISTORY_PROMPT, what="summary keeps each portfolio set with its dated turn",
         old='gave them ("RM asked about 1111").\n',
         new=r'''gave them ("RM asked about 1111"). Keep each portfolio set tied to its dated turn and speaker, not as a combined \
inventory. When the RM moves to another portfolio set, replace the superseded scope with the newer set; retain \
older IDs only when an unresolved item still needs them, and label them as that item's historical scope.
'''),
    dict(path=PORTFOLIO_PROMPT, what="required parameters: the portfolio IDs",
         old="required parameters only: the portfolio ID, and anything",
         new="required parameters only: the portfolio IDs, and anything"),
    dict(path=PORTFOLIO_PROMPT, what="one call with all IDs as a list when the schema takes a list",
         old="- One pass is normally enough: one call per portfolio per tool the objective needs, all in step 1."
             " Once those \\\n",
         new=r'''- One pass is normally enough: one call per tool the objective needs, passing all in-scope portfolio IDs together \
as a list when its schema supports a list. Use the exact parameter name and item type in that schema; never send \
a comma-separated string in place of a list or invent a list parameter. Make separate calls only when the schema \
accepts a single ID, the RM explicitly requests individual calls, or distinct constraints require separate calls. \
Reporting or comparing portfolios individually does not require individual tool calls. Make these calls in step 1. Once those \
'''),
    dict(path=PORTFOLIO_PROMPT, what="the figures' currency is effectiveCurrency",
         old="tools return them. Mark any figure you calculated yourself as calculated.\n",
         new=r'''tools return them. Mark any figure you calculated yourself as calculated.
- The currency of the figures in a tool result is its `effectiveCurrency` value. Ignore any default currency \
field in the result: it is not the currency of the data.
'''),
    dict(path=REACT_PROMPT, what="step 1: one call with all IDs as a list when the schema takes a list",
         old="- Step 1: make every call the objective needs at once, in parallel. When a tool takes one ID, make one"
             " call per ID.\n",
         new=r'''- Step 1: make every call the objective needs at once, in parallel. Prefer one call with all relevant IDs in a \
list when the schema supports it. Separate calls only for a single-ID schema, an explicit RM request for separate \
calls, or different constraints that cannot share one call; separate reporting alone is not such a request.
'''),
    dict(path=FINAL_PROMPT, what="the reporting currency is effectiveCurrency",
         old="valuation basis. Build the section in this order",
         new="valuation basis. The reporting currency is the data's `effectiveCurrency`, never a default currency"
             " field. Build the section in this order"),
    dict(path=SUFFICIENCY_PROMPT, what="portfolio's reporting currency is effectiveCurrency",
         old="  - portfolio: as-of date, portfolio ID, reporting currency, valuation basis and source for each"
             " portfolio;\n",
         new=r'''  - portfolio: as-of date, portfolio ID, reporting currency (the data's `effectiveCurrency`), valuation basis and \
source for each portfolio;
'''),
    # --- PROJECT_GUIDE.md ---
    dict(path=GUIDE, what="map-reduce: the loop checks accumulated results",
         old="from each chunk in parallel, and the results are merged.\n\n",
         new="from each chunk in parallel, and the results are merged.\n\n"
             "The ReAct loop checks both individual and accumulated tool results as soon as a batch returns, before"
             " its next\n"
             "reasoning call or forced summary. Earlier observations and their records are updated together when"
             " consolidated.\n"
             "The later evidence-level check remains in place for results merged across agents.\n\n"),
    dict(path=GUIDE, what="MAP_REDUCE_TRIGGER_TOKENS row",
         old="| `MAP_REDUCE_TRIGGER_TOKENS` | `40000` | A result (or one step's results together) above this is"
             " consolidated |\n",
         new="| `MAP_REDUCE_TRIGGER_TOKENS` | `40000` | A result or accumulated agent results above this are"
             " consolidated before the next reasoning/summary call |\n"),
    dict(path=GUIDE, what="steps: the analysis step",
         old="Token figures are estimates from `estimate_tokens`, the same sizer map-reduce uses.\n\n",
         new="Token figures are estimates from `estimate_tokens`, the same sizer map-reduce uses.\n\n"
             "ReAct agents also open an analysis step with the raw result size immediately after retrieval, before"
             " access review,\n"
             "consolidation or further reasoning. It closes when the agent finishes analysing the information, or as"
             " failed when\n"
             "analysis fails. Later retrieval batches announce their additional raw volume separately. The agent's"
             " own closing\n"
             "step reports the same raw size (`retrieved_tokens`), not the size left after map-reduce.\n\n"),
    dict(path=GUIDE, what="IDs: recent conversation first; one call with a list of IDs",
         old="A latest message that moves to a different client or account carries nothing over, at every step.\n\n",
         new="A latest message that moves to a different client or account carries nothing over, at every step.\n\n"
             "Recent conversation takes priority over the older summary's `Identifiers` section. That section is"
             " historical\n"
             "memory, not active portfolio scope; summary entries retain their dated speaker and portfolio set rather"
             " than\n"
             "merging IDs from different turns into one inventory.\n\n"
             "When a portfolio tool's schema supports a list of IDs, the prompt requests one call with all in-scope"
             " IDs.\n"
             "Separate calls are reserved for single-ID schemas, explicitly requested individual calls, or distinct"
             " constraints\n"
             "that cannot share one call. Per-portfolio reporting and comparisons still use batched retrieval.\n\n"),
    dict(path=GUIDE, what="span table: step.map_reduce_agent_output",
         old="| `step.<name>` | CHAIN | steps outside the graph: `load_history`, `map_reduce_tool_output`,"
             " `map_reduce_evidence` |\n",
         new="| `step.<name>` | CHAIN | steps outside the graph: `load_history`, `map_reduce_tool_output`,"
             " `map_reduce_agent_output`, `map_reduce_evidence` |\n"),
    dict(path=GUIDE, what="map-reduce spans at agent level",
         old="- Map-reduce: one step span per reduction, at agent level (`step.map_reduce_tool_output`, a large tool"
             " result) and\n",
         new="- Map-reduce: one step span per reduction, at agent level (`step.map_reduce_tool_output`, a large tool"
             " result or a\n"
             "  filling context; `step.map_reduce_agent_output`, an agent's results together over the trigger; both"
             " run before the\n"
             "  agent's next reasoning step) and\n"),
)

EDITS = EDITS_2026_12_24 + EDITS_2026_12_30
FILES = tuple(dict.fromkeys(edit["path"] for edit in EDITS))  # in first-edit order

BOM = b"\xef\xbb\xbf"


def read_file(path):
    """(text, has_bom, newline) with the file's text exactly as stored; newline is the file's own line ending."""
    raw = path.read_bytes()
    bom = raw.startswith(BOM)
    text = (raw[len(BOM):] if bom else raw).decode("utf-8")
    return text, bom, "\r\n" if "\r\n" in text else "\n"


def apply_edit(text, edit, newline):
    """(new text, status). The edit's texts are matched in the file's own line endings. Status starts with
    "apply", "skip" (already there) or "FAILED"."""
    old, new = edit["old"].replace("\n", newline), edit["new"].replace("\n", newline)
    count = text.count(old)
    if edit.get("every"):
        if count:
            return text.replace(old, new), "apply (%d place%s)" % (count, "" if count == 1 else "s")
        if new in text:
            return text, "skip (already there)"
        return text, "FAILED: text not found: %r" % edit["old"]
    if edit.get("done", edit["new"]).replace("\n", newline) in text:
        return text, "skip (already there)"
    if count == 1:
        return text.replace(old, new), "apply"
    if count == 0 and edit.get("append"):
        block = edit["append"].replace("\n", newline)
        return text.rstrip("\r\n") + newline * 3 + block, "apply (at the END of the file: %r not found)" % edit["old"]
    if count == 0:
        return text, "FAILED: anchor not found: %r" % edit["old"]
    return text, "FAILED: anchor found %d times, expected once: %r" % (count, edit["old"])


def check_result(rel, text):
    """Problems with an edited file, or [] when it is fine. Compiles a .py file (nothing is imported or run)."""
    if not rel.endswith(".py"):
        return []
    try:
        tree = ast.parse(text, filename=rel)
        compile(tree, rel, "exec")
    except SyntaxError as exc:
        return ["%s would not compile: %s (line %s)" % (rel, exc.msg, exc.lineno)]
    if rel != FINAL_PROMPT:
        return []
    problems = []
    if "<sup>AI Generated</sup>" in text:
        problems.append("%s still contains <sup>AI Generated</sup>" % rel)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "FINAL_AGENT_SYSTEM_PROMPT" for t in node.targets):
            names = {getattr(n.value, "id", "?") for n in ast.walk(node.value) if isinstance(n, ast.FormattedValue)}
            if names - {"AI_GENERATED_MARKER"}:
                problems.append("%s: the system prompt now reads {%s} as a placeholder; write a literal brace there "
                                "as {{ or }}" % (rel, ", ".join(sorted(names - {"AI_GENERATED_MARKER"}))))
            return problems
    return problems + ["%s: FINAL_AGENT_SYSTEM_PROMPT not found" % rel]


def app_imports(text):
    """{(module, name)} for each 'from app.<module> import <name>' in this source."""
    return {
        (node.module, alias.name)
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").startswith("app.")
        for alias in node.names
    }


def defined_names(text):
    """Names a module defines at its top level: assignments, functions, classes and imports."""
    names = set()
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(n.id for target in targets for n in ast.walk(target) if isinstance(n, ast.Name))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    return names


def missing_imports(target, results):
    """Names the edits newly import from app modules that are not defined there: the app would not start."""
    problems = []
    for rel, (old, new, _) in results.items():
        if not rel.endswith(".py") or old == new:
            continue
        for module, name in sorted(app_imports(new) - app_imports(old)):
            if module in NOT_CHECKED_MODULES:
                continue
            base = module.replace(".", "/")
            source = next((p for p in (base + ".py", base + "/__init__.py") if (target / p).is_file()), None)
            if source is None:
                problems.append("%s imports %s from %s, which is not in this project" % (rel, name, module))
                continue
            text = results[source][1] if source in results else read_file(target / source)[0]
            if name not in defined_names(text) and not (target / base / (name + ".py")).is_file():
                problems.append("%s imports %s from %s, which does not define it (add it there by hand)"
                                % (rel, name, source))
    return problems


def build_patch(target):
    """{rel: (old text, new text, bom)} for every file, the status line of each edit, and the problems found."""
    results, statuses, problems = {}, [], []
    for rel in FILES:
        path = target / rel
        if not path.is_file():
            problems.append("%s not found" % rel)
            continue
        try:
            text, bom, newline = read_file(path)
        except UnicodeDecodeError:
            problems.append("%s is not UTF-8 text" % rel)
            continue
        new_text = text
        for edit in (e for e in EDITS if e["path"] == rel):
            new_text, status = apply_edit(new_text, edit, newline)
            statuses.append((rel, edit["what"], status))
            if status.startswith("FAILED"):
                problems.append("%s: %s: %s" % (rel, edit["what"], status))
        if new_text != text:
            problems += check_result(rel, new_text)
        results[rel] = (text, new_text, bom)
    if not problems:  # every edited file compiles, so its imports can be read
        problems += missing_imports(target, results)
    return results, statuses, problems


def show_diff(rel, old, new):
    lines = difflib.unified_diff(
        old.replace("\r\n", "\n").splitlines(True), new.replace("\r\n", "\n").splitlines(True),
        fromfile="a/" + rel, tofile="b/" + rel,
    )
    sys.stdout.writelines(lines)
    print("")


def _confirm(question):
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def main():
    if hasattr(sys.stdout, "reconfigure"):  # a Windows console cannot print every character in the diff
        sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description="Apply the rm-agent edits up to %s to the project in this folder." % PATCH_DATE)
    parser.add_argument("--target", default=str(Path(__file__).resolve().parent),
                        help="Project root to update (default: the folder this file sits in).")
    parser.add_argument("--dry-run", action="store_true", help="Show the changes as a diff and change nothing.")
    parser.add_argument("--yes", action="store_true", help="Apply without asking.")
    args = parser.parse_args()

    target = Path(args.target).resolve()
    print("Target: %s" % target)
    print("Patch : up to %s (targeted edits in %d files; files are never replaced whole)" % (PATCH_DATE, len(FILES)))
    if not (target / TARGET_MARKER).is_file():
        print("This is not the rm-agent project root (no %s). Nothing was changed." % TARGET_MARKER)
        return 1

    results, statuses, problems = build_patch(target)
    print("")
    for rel, what, status in statuses:
        print("  %-31s %-70s %s" % (rel, what, status))
    print("")
    if problems:
        print("Nothing was changed, because:")
        for problem in problems:
            print("  - %s" % problem)
        print("Make that edit by hand (the patch text is in EDITS in this file), then run this again: the edits "
              "already there are skipped.")
        return 1

    changed = [rel for rel in FILES if results[rel][0] != results[rel][1]]
    if not changed:
        print("Nothing to do: every edit is already in this project.")
        return 0
    if args.dry_run:
        for rel in changed:
            show_diff(rel, results[rel][0], results[rel][1])
        print("Dry run: nothing was changed. Files that would change: %s" % ", ".join(changed))
        return 0
    if not args.yes and not _confirm("Write these edits to %d file(s)? [y/N] " % len(changed)):
        print("Cancelled: nothing was changed.")
        return 0

    for rel in changed:
        _, new_text, bom = results[rel]
        (target / rel).write_bytes((BOM if bom else b"") + new_text.encode("utf-8"))
        print("  updated  %s" % rel)
    print("")
    print("Done: %d file(s) updated. No other file was written; app/constants.py was only read, app/config.py and "
          ".env* were not read." % len(changed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
