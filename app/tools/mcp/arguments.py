"""Arguments of an MCP call that belong to the caller, not to the model.

A tool schema sometimes declares an argument only the host can fill truthfully: the correlation id that ties
every call of one flow together. Left to the model it is invented, different on each call, and correlates
nothing. So the schema is read once for the name the server chose for it, and every call carries the host's
value instead.

Standalone: the standard library only, and no notion of what is being enforced - the caller passes the names to
look for and the value to set - so another project can use it by importing these functions.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

_SEPARATORS = re.compile(r"[^a-z0-9]+")


def normalized(name: Any) -> str:
    """Comparable form of an argument name: lowercase, separators removed ("x-Correlation_ID" -> xcorrelationid)."""
    return _SEPARATORS.sub("", str(name).lower())


def find_argument(schema: Mapping[str, Any] | None, aliases: Iterable[str]) -> str:
    """The schema's own name for the first top-level property matching one of the aliases; "" when it has none.

    The name is returned as the schema spells it, because that is the key the server expects.
    """
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    if not isinstance(properties, Mapping):
        return ""
    wanted = {normalized(alias) for alias in aliases}
    return next((str(name) for name in properties if normalized(name) in wanted), "")


def enforce(arguments: Mapping[str, Any], name: str, value: Any) -> dict[str, Any]:
    """Copy of the arguments with `name` set to `value`; unchanged when there is no name or no value to set."""
    enforced = dict(arguments)
    if name and value:
        enforced[name] = value
    return enforced


def without_argument(schema: Mapping[str, Any] | None, name: str) -> dict[str, Any]:
    """Copy of the schema with that property removed, and taken out of `required` with it."""
    copied = dict(schema or {})
    if not name:
        return copied
    properties = copied.get("properties")
    if isinstance(properties, Mapping) and name in properties:
        copied["properties"] = {key: value for key, value in properties.items() if key != name}
    required = copied.get("required")
    if isinstance(required, list) and name in required:
        copied["required"] = [item for item in required if item != name]
    return copied
