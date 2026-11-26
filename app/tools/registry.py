"""Single place that decides which tool implementations the agents use."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from app.constants import AGENT_CLIENT_INTERACTION, AGENT_PORTFOLIO
from app.tools.admin_client import UniqueAdminAgentClient
from app.tools.base import ExternalAgentClient, ToolProvider
from app.tools.mcp import McpToolProvider


@dataclass(frozen=True)
class ToolRegistry:
    portfolio: ToolProvider
    crm: ToolProvider
    admin: ExternalAgentClient


@lru_cache(maxsize=1)
def get_tool_registry() -> ToolRegistry:
    """MCP-backed tools for the ReAct agents: each uses the MCP servers listed for it in MCP_<AGENT>_SERVER_IDS.

    The providers hold no per-turn state: each run resolves its tools from the MCP servers on its task.
    """
    return ToolRegistry(
        portfolio=McpToolProvider(AGENT_PORTFOLIO),
        crm=McpToolProvider(AGENT_CLIENT_INTERACTION),
        admin=UniqueAdminAgentClient(),
    )
