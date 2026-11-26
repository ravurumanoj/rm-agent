"""Time limits read from settings, shared by the graph and by integrations that wait inside a node.

Usage:
    seconds = node_timeout_seconds("admin_agent")   # NODE_TIMEOUT_OVERRIDES entry, else NODE_TIMEOUT_SECONDS
"""

from __future__ import annotations

from app.config import settings


def node_timeout_seconds(node: str) -> float:
    """Time limit of one graph node: its NODE_TIMEOUT_OVERRIDES entry, else NODE_TIMEOUT_SECONDS."""
    return float(settings.NODE_TIMEOUT_OVERRIDES.get(node, settings.NODE_TIMEOUT_SECONDS))
