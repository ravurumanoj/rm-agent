"""How an MCP tool call is made: through Unique (MCP.call_tool), as the turn's user, in the turn's chat.

Unique owns the connection to the MCP server and the user's login to it. A call refused because the user is not
connected (or the session expired) becomes a ConnectorAuthError, which the RM is told about with the instruction to
connect the connector.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from app.components.resilience import ConnectorAuthError, status_code_of
from app.services.unique_chat import current_chat_context
from app.services.unique_sdk_client import configure_unique_sdk
from app.tools.mcp.results import McpCallResult, result_from_response
from app.utils.logger import logger

_AUTH_HINTS = (
    "unauthorized", "unauthorised", "not connected", "not authenticated", "unauthenticated",
    "authentication required", "authorization required", "login required", "reconnect", "oauth",
    "token expired", "expired token", "invalid_token", "invalid token", "no credential", "missing credential",
)


def _looks_like_auth(text: str, status: int | None = None) -> bool:
    """401, or a login hint in the message. A bare 403 can be a data entitlement refusal, which connecting does not
    fix, so it is not treated as a login problem."""
    return status == 401 or any(hint in (text or "").lower() for hint in _AUTH_HINTS)


class McpTransport(Protocol):
    async def call(self, *, name: str, arguments: dict[str, Any], connector: str) -> McpCallResult: ...


class UniqueMcpTransport:
    """Calls the tool through Unique, as the turn's user, in the turn's chat and assistant message."""

    async def call(self, *, name: str, arguments: dict[str, Any], connector: str) -> McpCallResult:
        ctx = current_chat_context.get()
        if ctx is None or not ctx.chat_id or not ctx.message_id:
            raise RuntimeError("MCP tools can only be called within a Unique chat turn that has an assistant message")
        mcp = configure_unique_sdk().MCP
        params: dict[str, Any] = {
            **ctx.identity, "name": name, "chatId": ctx.chat_id, "messageId": ctx.message_id, "arguments": arguments,
        }
        try:
            call_async = getattr(mcp, "call_tool_async", None)
            response = await call_async(**params) if call_async else await asyncio.to_thread(mcp.call_tool, **params)
        except Exception as exc:
            if _looks_like_auth(str(exc), status_code_of(exc)):
                logger.warning("[MCP] not_connected connector=%s tool=%s error=%s", connector, name, exc)
                raise ConnectorAuthError(connector) from exc
            raise
        result = result_from_response(response)
        if result.is_error and _looks_like_auth(result.text):
            logger.warning("[MCP] not_connected connector=%s tool=%s result=%s", connector, name, result.text[:200])
            raise ConnectorAuthError(connector)
        return result
