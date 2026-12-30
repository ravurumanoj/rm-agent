"""The MCP servers and tools Unique resolved for a turn (webhook payload.mcpServers), read from the graph state.

The webhook keeps them in the state exactly as Unique sends them (plain JSON), so they survive the checkpoint; this
module turns that JSON into small read-only objects. Anything malformed is skipped, never raised.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CatalogTool:
    name: str  # namespaced <server>_<tool>, the name MCP.call_tool expects
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    system_prompt: str = ""
    tool_format_information: str = ""
    reference_mapping: dict[str, Any] = field(default_factory=dict)
    agent: str = ""  # the agent the payload assigns this tool to ("portfolio", "client_interaction"), lowercase


@dataclass(frozen=True)
class CatalogServer:
    id: str
    name: str
    system_prompt: str = ""
    tools: tuple[CatalogTool, ...] = ()


def _text(value: Any) -> str:
    return str(value).strip() if value else ""


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def tag_tools(servers: list[dict[str, Any]], configuration: dict[str, Any] | None) -> list[dict[str, Any]]:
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


def parse_catalog(raw: list[dict[str, Any]] | None) -> list[CatalogServer]:
    servers: list[CatalogServer] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        tools = tuple(
            CatalogTool(
                name=_text(tool.get("name")),
                description=_text(tool.get("description")),
                input_schema=_dict(tool.get("inputSchema")),
                system_prompt=_text(tool.get("systemPrompt")),
                tool_format_information=_text(tool.get("toolFormatInformation")),
                reference_mapping=_dict(tool.get("referenceMapping")),
                agent=_text(tool.get("agent")).lower(),
            )
            for tool in item.get("tools") or []
            if isinstance(tool, dict) and _text(tool.get("name"))
        )
        servers.append(
            CatalogServer(
                id=_text(item.get("id")),
                name=_text(item.get("name")),
                system_prompt=_text(item.get("systemPrompt")),
                tools=tools,
            )
        )
    return servers


def catalog_summary(raw: list[dict[str, Any]] | None) -> str:
    """One log-friendly line: server name (tool count)."""
    servers = parse_catalog(raw)
    return ", ".join(f"{server.name or server.id}({len(server.tools)})" for server in servers) or "none"
