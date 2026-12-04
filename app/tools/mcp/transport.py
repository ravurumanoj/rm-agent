"""How an MCP tool call is made: through Unique (MCP.call_tool), as the turn's user, in the turn's chat.

Unique owns the connection to the MCP server and the user's login to it. A call refused because the user is not
connected (or the session expired) becomes a ConnectorAuthError, which the RM is told about with the instruction to
connect the connector.
"""

from __future__ import annotations

import time
from typing import Any, Protocol

from app.components.resilience import ConnectorAuthError, EntitlementError, status_code_of
from app.constants import ACCESS_VALIDATION_KEY, MCP_BLOCKING_POOL_WORKERS
from app.services.unique_chat import current_chat_context
from app.services.unique_sdk_client import configure_unique_sdk
from app.tools.mcp.results import McpCallResult, result_from_response
from app.utils.blocking import BlockingPool
from app.utils.logger import logger, preview

# Used only when the installed SDK has no async call_tool: that path blocks a thread for the whole call, and on
# asyncio's shared default executor a few of them would queue behind the LLM calls (app/utils/blocking.py).
_MCP_POOL = BlockingPool("mcp", MCP_BLOCKING_POOL_WORKERS, log=logger)

# Two different refusals that read almost alike, and must never be confused:
#
#   not connected  -> the RM has no session with this connector. They fix it with the Connect button.
#   not entitled   -> the connector is working and will not hand over these records. Connecting changes nothing,
#                     and telling the RM to press Connect would send them round a loop that cannot end.
#
# Only an unmistakable sign of a missing session counts as the first. Everything else that reads as a refusal is
# the second, including a bare "unauthorized": sources use that word for both, and of the two possible mistakes,
# offering a pointless Connect button is the one the RM cannot recover from.
_NOT_CONNECTED_HINTS = (
    "not connected", "not authenticated", "unauthenticated", "authentication required", "authorization required",
    "login required", "reconnect", "oauth", "token expired", "expired token", "invalid_token", "invalid token",
    "no credential", "missing credential",
)
_NOT_ENTITLED_HINTS = (
    "unauthorized", "unauthorised", "not authorized", "not authorised", "forbidden", "not entitled",
    "entitlement", "permission denied", "permissiondenied", "access denied", "accessdenied", "no access",
    "not permitted",
)


def _looks_not_connected(text: str, status: int | None = None) -> bool:
    """A missing or expired session with the connector: 401, or wording that can only mean signing in again."""
    lowered = (text or "").lower()
    # The source's own access report is never a session problem, however it is worded: it is the source saying
    # which records this RM may see (app/services/access_review.py asks the RM about those).
    if ACCESS_VALIDATION_KEY.lower() in lowered:
        return False
    return status == 401 or any(hint in lowered for hint in _NOT_CONNECTED_HINTS)


def _looks_not_entitled(text: str, status: int | None = None) -> bool:
    """The source refusing data this user may not see. A 403 is exactly this, which is why it is not a 401."""
    lowered = (text or "").lower()
    if ACCESS_VALIDATION_KEY.lower() in lowered:
        return True
    return status == 403 or any(hint in lowered for hint in _NOT_ENTITLED_HINTS)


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
        # The hop the agent's own [TOOL] line cannot see: which connector, as which user, in which chat. It is
        # where a tool that "times out" usually turns out to be a Unique call that never came back.
        logger.debug(
            "[MCP] call_started connector=%s tool=%s chat_id=%s message_id=%s user_id=%s args=%s",
            connector or "-", name, ctx.chat_id, ctx.message_id, ctx.identity.get("user_id", "-"), preview(arguments),
        )
        started = time.perf_counter()
        try:
            call_async = getattr(mcp, "call_tool_async", None)
            response = await call_async(**params) if call_async else await _MCP_POOL.run(mcp.call_tool, **params)
        except Exception as exc:
            # Checked in this order on purpose: the not-connected wording is specific, the not-entitled wording
            # is broad, so the specific one gets first refusal on anything ambiguous.
            if _looks_not_connected(str(exc), status_code_of(exc)):
                logger.warning("[MCP] not_connected connector=%s tool=%s error=%s", connector, name, exc)
                raise ConnectorAuthError(connector) from exc
            if _looks_not_entitled(str(exc), status_code_of(exc)):
                logger.warning("[MCP] not_entitled connector=%s tool=%s error=%s", connector, name, exc)
                raise EntitlementError(str(exc), connector) from exc
            logger.debug(
                "[MCP] call_failed connector=%s tool=%s duration_ms=%s error=%s: %s",
                connector or "-", name, _elapsed_ms(started), type(exc).__name__, exc,
            )
            raise
        result = result_from_response(response)
        if result.is_error and _looks_not_connected(result.text):
            logger.warning("[MCP] not_connected connector=%s tool=%s result=%s", connector, name, result.text[:200])
            raise ConnectorAuthError(connector)
        if result.is_error and _looks_not_entitled(result.text):
            logger.warning("[MCP] not_entitled connector=%s tool=%s result=%s", connector, name, result.text[:200])
            raise EntitlementError(result.text, connector)
        logger.debug(
            "[MCP] call_returned connector=%s tool=%s duration_ms=%s is_error=%s chars=%s",
            connector or "-", name, _elapsed_ms(started), result.is_error, len(result.text or ""),
        )
        return result


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
