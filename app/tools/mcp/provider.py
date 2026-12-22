"""The tools one ReAct agent gets for a run: every tool of the MCP servers configured for it.

Which servers an agent uses: MCP_<AGENT>_SERVER_IDS (app/config.py or the environment), a comma-separated list of
Unique MCP server ids, OR the payload itself, which tags each tool with its agent ("agent": "portfolio" next to the
tool's name; the value per agent is MCP_<AGENT>_AGENT_TAG), so a server re-created with a new id is still found.
Per run (tools depend on the turn, so nothing is cached):
1. the servers Unique sent on the event (carried by the task from the graph state) are filtered to the agent's ids
   or tags; a server found only by its tags gives just the tools tagged for this agent;
2. every tool of those servers is offered as is: its description and input schema, and its name without the MCP
   server-id prefix (that id changes; MCP.call_tool still gets Unique's full name). The model's arguments
   are sent unchanged, with one exception: an argument the schema declares for the correlation id always carries
   this flow's id (the spellings looked for are MCP_CORRELATION_ID_ARGUMENTS in app/constants.py), never a value
   the model invented. The server validates the arguments and applies its own defaults;
3. a call the server rejects (wrong or missing value, wrong type) is logged as a warning and returned to the model
   with the server's message and the tool's schema, so it can correct the call;
4. a configured server that is not on the event (not enabled / not connected), or an empty id list, is reported as
   a missing connector: the RM is told no connector was found and to enable it;
5. the servers' own prompts form the agent's <tool_guidance> block.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool

from app.config import settings
from app.constants import MCP_CORRELATION_ID_ARGUMENTS
from app.observability.context import NO_CORRELATION_ID, get_correlation_id
from app.schemas.agent_io import AgentTask
from app.tools.mcp.arguments import enforce, find_argument, without_argument
from app.tools.mcp.catalog import CatalogServer, CatalogTool, parse_catalog
from app.tools.mcp.results import to_tool_output
from app.tools.mcp.transport import McpTransport, UniqueMcpTransport
from app.utils.logger import logger, preview

_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_MAX_NAME = 64  # function-name limit of the model APIs
_MAX_ERROR_CHARS = 1500


class ToolRejectedError(ValueError):
    """The server answered the call with an error (isError). Non-retryable: the model may correct its arguments."""


@dataclass
class ResolvedTools:
    tools: list[BaseTool] = field(default_factory=list)
    # Connectors the RM must enable: a server's name when Unique sent it without tools, "" when none was found.
    missing_connectors: list[str] = field(default_factory=list)
    guidance: str = ""


def agent_server_ids(agent_id: str) -> list[str]:
    """MCP_<AGENT>_SERVER_IDS from app/config.py, or from the environment when config.py predates the setting."""
    name = f"MCP_{agent_id.upper()}_SERVER_IDS"
    value = getattr(settings, name, None)
    if value is None:
        value = os.getenv(name, "")
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def agent_tag(agent_id: str) -> str:
    """MCP_<AGENT>_AGENT_TAG: the payload's "agent" value that marks a tool as this agent's (lowercase). From
    app/config.py, or the environment when config.py predates the setting; the agent's own id when neither sets one."""
    name = f"MCP_{agent_id.upper()}_AGENT_TAG"
    value = getattr(settings, name, None) or os.getenv(name, "")
    return str(value).strip().lower() or agent_id


def _neutralize(text: str) -> str:
    """Light guard on text the MCP server supplies: it cannot open or close our prompt blocks."""
    from app.agents.orchestrator.context import neutralize_delimiters  # late import: the agents import the tools

    return neutralize_delimiters(text or "").strip()


def _correlation_id() -> str:
    """This flow's correlation id, or "" when none is bound: then the call goes out as the model wrote it."""
    correlation_id = get_correlation_id()
    return "" if correlation_id == NO_CORRELATION_ID else correlation_id


def _model_name(server: CatalogServer, tool: CatalogTool, taken: set[str]) -> str:
    """The name the model, the traces and the references see: Unique's "<server id>_<tool>" without the server id,
    which changes whenever the server is re-created. Kept whole when another server of this agent already offers a
    tool of that short name, so neither is lost."""
    full = _NAME_CHARS.sub("_", tool.name)
    prefix = _NAME_CHARS.sub("_", server.id).lower() + "_"
    short = full[len(prefix):].lstrip("_") if server.id and full.lower().startswith(prefix) else full
    name = (short or full)[:_MAX_NAME]
    return full[:_MAX_NAME] if name in taken else name


def _build_tool(server: CatalogServer, tool: CatalogTool, transport: McpTransport, name: str) -> BaseTool:
    connector = server.name
    # The correlation id is the host's to set: a tool that asks for one gets this flow's id, whatever the model
    # wrote for it. Resolved once, here, because the schema is the same for every call of this tool.
    correlation_argument = find_argument(tool.input_schema, MCP_CORRELATION_ID_ARGUMENTS)
    # Kept out of the citation: it says nothing about the data, and the descriptor puts every required argument
    # on the reference card the RM reads (app/services/call_descriptor.py).
    citation_schema = without_argument(tool.input_schema, correlation_argument)
    if correlation_argument:
        logger.debug(
            "[MCP] correlation_argument connector=%s tool=%s argument=%s", connector or "-", tool.name,
            correlation_argument,
        )

    async def _run(**arguments: Any) -> dict[str, Any]:
        # The argument stays in the schema the model sees, so a server that requires it never gets a call
        # without one; whatever value came back with the call is replaced here.
        call_arguments = enforce(arguments, correlation_argument, _correlation_id())
        # MCP.call_tool needs Unique's full name (with the server-id prefix); `name` is only what is shown.
        result = await transport.call(name=tool.name, arguments=call_arguments, connector=connector)
        if result.is_error:
            logger.warning(
                "[MCP] tool_error connector=%s tool=%s args=%s error=%s", connector, tool.name,
                preview(call_arguments), preview(result.text),
            )
            raise ToolRejectedError(f"{connector or 'The server'} returned an error: {result.text[:_MAX_ERROR_CHARS]}")
        output = to_tool_output(
            result, connector=connector, tool_name=name, arguments=call_arguments,
            reference_mapping=tool.reference_mapping, input_schema=citation_schema,
        )
        output.content = _neutralize(output.content)
        return output.model_dump()

    return StructuredTool(
        name=name,
        description=(f"[{connector}] " if connector else "") + (_neutralize(tool.description) or name),
        args_schema=tool.input_schema or {"type": "object", "properties": {}},
        coroutine=_run,
        # Read by the tool executor: one circuit breaker per server, and the connector name for a not-connected error.
        metadata={"connector": connector, "breaker_key": f"mcp:{server.id}"},
    )


class McpToolProvider:
    """Tool provider of one ReAct agent, backed by the MCP servers configured for it."""

    def __init__(
        self, agent_id: str, *, server_ids: list[str] | None = None, transport: McpTransport | None = None
    ) -> None:
        self.agent_id = agent_id
        self._server_ids = server_ids
        self._transport = transport

    def resolve(self, task: AgentTask | None = None) -> ResolvedTools:
        server_ids = self._server_ids if self._server_ids is not None else agent_server_ids(self.agent_id)
        transport = self._transport or UniqueMcpTransport()
        catalog = parse_catalog(task.mcp_servers if task else [])
        # This agent's servers: the configured ids OR the servers whose tools the payload tags with this agent.
        tag = agent_tag(self.agent_id)
        tagged = {server.id for server in catalog if any(tool.agent == tag for tool in server.tools)}
        servers = [server for server in catalog if server.id in server_ids or server.id in tagged]
        resolved = ResolvedTools()
        guidance: list[str] = []
        names: set[str] = set()

        for server in servers:
            if not server.tools:  # on the event but no tool enabled: the RM has to enable / connect it
                resolved.missing_connectors.append(server.name)
                continue
            shown: dict[str, str] = {}  # Unique's full tool name -> the name the model sees
            for tool in server.tools:
                if server.id not in server_ids and tool.agent != tag:
                    continue  # a server found only by its tags gives just the tools tagged for this agent
                name = _model_name(server, tool, names)
                if name in names:
                    logger.warning("[MCP] duplicate_tool_skipped server=%s tool=%s", server.id, tool.name)
                    continue
                if name != tool.name:
                    logger.debug("[MCP] tool_named server=%s tool=%s model_name=%s", server.id, tool.name, name)
                names.add(name)
                shown[tool.name] = name
                resolved.tools.append(_build_tool(server, tool, transport, name))
            notes = [_neutralize(server.system_prompt)] + [
                f"{shown[tool.name]}: {text}"
                for tool in server.tools
                if tool.name in shown
                for text in (_neutralize(tool.system_prompt), _neutralize(tool.tool_format_information))
                if text
            ]
            notes = [note for note in notes if note]
            if notes:
                guidance += [f"{server.name or server.id} tools:", *(f"- {note}" for note in notes)]

        found = {server.id for server in servers}
        # Once the payload's tags have found this agent's servers, a configured id missing from the event is an old id.
        if not found or (not tagged and any(server_id not in found for server_id in server_ids)):
            resolved.missing_connectors.append("")  # its name is unknown: it never came with the event
        if resolved.missing_connectors:
            guidance.append(
                "Some of this agent's data connectors are not available in this run, so their data cannot be "
                'retrieved. List that data under "Not found:" and say that its connector is not connected.'
            )
        if guidance:
            resolved.guidance = "<tool_guidance>\n" + "\n".join(guidance) + "\n</tool_guidance>"

        logger.info(
            "[MCP] tools_resolved agent=%s configured_servers=%s tag=%s tagged_servers=%s found_servers=%s tools=%s "
            "missing_connectors=%s",
            self.agent_id, server_ids, tag, sorted(tagged), sorted(found), [tool.name for tool in resolved.tools],
            resolved.missing_connectors,
        )
        return resolved
