"""Turns an MCP tool result into the ToolOutput the agents reason over and cite.

The content the model reads is the server's own text. Sources: when the tool carries Unique's referenceMapping
(listPath, titlePath / titleTemplate, detailsPath) there is one source per record; otherwise one source for the
call. A record that carries a real link (e.g. an Outlook email's webLink) puts it on its source; records without
one (e.g. AAA, Fano) are static content citations (title and excerpt, no link).

A call-level source describes the call instead of a document, because that is all there is to cite: the tool,
and the values that make this call different from the next one - the account, the period, the limit. They are
read off the call by app/services/call_descriptor.py, against the field spec in app/constants.py, and never
from the model. Such a source carries no link: it answers with figures, not with something to open.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from app.components.react.models import SourceItem, ToolOutput
from app.constants import ACCESS_VALIDATION_KEY, CITATION_FIELDS
from app.services.call_descriptor import describe_call, format_card, format_title
from app.utils.logger import logger

_TEMPLATE_FIELD = re.compile(r"\{([A-Za-z0-9_.]+)\}")
_EMPTY_BRACKETS = re.compile(r"\(\s*\)|\[\s*\]")
_UUID = re.compile(r"^[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}$", re.IGNORECASE)
_URL_FIELDS = ("webLink", "web_link", "url", "link")
_SNIPPET_CHARS = 300


@dataclass(frozen=True)
class McpCallResult:
    text: str
    is_error: bool = False


def _get(obj: Any, key: str, default: Any = None) -> Any:
    return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)


def _access_validation(data: Any) -> dict[str, Any] | None:
    """The server's own report on what the caller was allowed to see, when the payload carries one.

    Kept apart from the text because a result this large is later condensed, and the report must survive that:
    it is what tells the turn to go back to the RM about the records it could not read.
    """
    if not isinstance(data, dict):
        return None
    access = data.get(ACCESS_VALIDATION_KEY)
    return access if isinstance(access, dict) else None


def result_from_response(response: Any) -> McpCallResult:
    """Text of an MCP.call_tool response. Only `content` is guaranteed; a non-text block is named, not dropped."""
    blocks: list[str] = []
    for item in _get(response, "content") or []:
        kind, text, resource = _get(item, "type", "unknown"), _get(item, "text"), _get(item, "resource")
        if kind == "text" and text:
            blocks.append(str(text))
        elif kind == "resource" and _get(resource, "text"):
            blocks.append(str(_get(resource, "text")))
        else:
            blocks.append(f"[{kind} content]")
    return McpCallResult(text="\n\n".join(blocks), is_error=bool(_get(response, "isError", False)))


def _path(obj: Any, path: str | None) -> Any:
    if not path:
        return None
    for part in path.split("."):
        if isinstance(obj, dict):
            obj = obj.get(part)
        elif isinstance(obj, list) and part.isdigit() and int(part) < len(obj):
            obj = obj[int(part)]
        else:
            return None
    return obj


def _render(template: str, record: Any) -> str:
    """Fills the template; a field the record lacks leaves no empty "()" or dangling separator behind."""
    text = _TEMPLATE_FIELD.sub(lambda match: str(_path(record, match.group(1)) or ""), template)
    return " ".join(_EMPTY_BRACKETS.sub("", text).split()).strip(" -—:,")


def _digest(value: Any) -> str:
    return hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:10]


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID.match(value.strip()))


def _without_uuids(arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments that identify a call for its reference: a UUID value (a correlation or request id) changes from
    call to call and says nothing about the data, so with it the same call would show up as a second reference."""
    return {key: value for key, value in arguments.items() if not _is_uuid(value)}


def _url(record: Any) -> str:
    """The record's own link, when it has one (http/https only)."""
    if not isinstance(record, dict):
        return ""
    return next((str(record[key]) for key in _URL_FIELDS if str(record.get(key) or "").startswith("http")), "")


def _parse(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def to_tool_output(
    result: McpCallResult,
    *,
    connector: str,
    tool_name: str,
    arguments: dict[str, Any],
    reference_mapping: dict[str, Any] | None = None,
    input_schema: dict[str, Any] | None = None,
) -> ToolOutput:
    text = result.text.strip()
    if not text:
        return ToolOutput(content="", sources=[])
    mapping = reference_mapping or {}
    data = _parse(text)
    access = _access_validation(data)
    list_path = mapping.get("listPath")
    # What this call can say about itself; also the fallback title of a mapped record that has none.
    descriptor = describe_call(
        tool_name=tool_name, connector=connector, arguments=arguments, response=data,
        input_schema=input_schema, fields=CITATION_FIELDS,
    )
    title = format_title(descriptor)

    if data is None or not (list_path or mapping.get("titlePath") or mapping.get("titleTemplate")):
        # No mapping for this tool (or plain text): one source for the whole result, describing the call. The
        # result is kept as the preview only when the call itself filled no field at all.
        source_id = f"{tool_name}:{_digest(_without_uuids(arguments))}"
        logger.debug("[CITATION] tool_source tool=%s source_id=%s title=%s", tool_name, source_id, title)
        return ToolOutput(
            content=text,
            access_validation=access,
            sources=[SourceItem(source_id=source_id, title=title, uri="",
                                snippet=format_card(descriptor, fallback=text[:_SNIPPET_CHARS]),
                                source=connector)],
        )

    records = _path(data, list_path) if list_path else data
    records = records if isinstance(records, list) else [records]
    if not records:
        return ToolOutput(content="[]", sources=[])  # the call worked and the source had nothing: "no data"

    sources = []
    for index, record in enumerate(records):
        record_title = (
            _render(mapping["titleTemplate"], record) if mapping.get("titleTemplate")
            else str(_path(record, mapping.get("titlePath")) or "")
        ) or f"{title} ({index + 1})"
        snippet = _path(record, mapping.get("detailsPath"))
        if not isinstance(snippet, str) or not snippet.strip():
            snippet = json.dumps(record, ensure_ascii=False, default=str)
        record_id = record.get("id") if isinstance(record, dict) else None
        record_id = None if _is_uuid(record_id) else record_id  # a UUID id is often new on every response
        sources.append(
            SourceItem(
                source_id=f"{tool_name}:{record_id or _digest([_without_uuids(arguments), record_title, _url(record)])}",
                title=record_title,
                uri=_url(record),
                snippet=snippet.strip()[:_SNIPPET_CHARS],
                source=connector,
            )
        )
    logger.debug("[CITATION] tool_sources tool=%s sources=%s", tool_name, [(s.source_id, s.title) for s in sources])
    return ToolOutput(content=text, sources=sources, access_validation=access)
