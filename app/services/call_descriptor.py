"""Human-readable description of one tool call, for the citation its result becomes.

What makes one call's reference different from the next is the call itself: which tool, for which account,
over which period, with which limit. Which of those values a reference shows is configuration, not code: the
caller passes a field spec (app/constants.py CITATION_FIELDS) and this module resolves it against the call, so
a tool nobody planned for still gets a reference naming what was fetched.

Every value comes from the call, never from a model, and each is looked for in three places, in this order:
1. the response - what the server actually used, and the only truthful source when the agent passed nothing
   and the server applied its own defaults (the portfolio agent is told to leave date parameters out);
2. the arguments the agent sent;
3. the default the tool's input schema declares for that argument.
A value that does not look like what its field asks for (a date field holding an email address, because a tool
happens to name its sender "from") is skipped, and the next key or source is tried.

What the spec does not name, the tool's own schema still can: an argument the schema marks required is what
identifies the call, so one that no field of the spec claimed is shown after them, labelled from the schema.
A tool that calls its account "custodyAccountRef" is cited with it without being named anywhere.

Standalone: the standard library only, so another project can use it by passing its own field spec.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

_SEPARATORS = re.compile(r"[^a-z0-9]+")
_WORD_SPLIT = re.compile(r"[^A-Za-z0-9]+")
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_PLACEHOLDER = re.compile(r"\{([A-Za-z0-9_]+)\}")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_LIKE = re.compile(r"^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{8}$)")
_NUMBER_LIKE = re.compile(r"^[+-]?\d[\d,]*(\.\d+)?$")

# Objects inside the response that are searched besides its top level, by normalized key. Lists are never
# entered: the "date" of the first row of a transaction list is not the period of the call.
_RESPONSE_CONTAINERS = frozenset(
    {"meta", "metadata", "header", "summary", "period", "parameters", "params", "request", "query", "filters"}
)
# Dropped from the front of a tool name: they add nothing to a reference the RM reads.
_VERB_PREFIXES = frozenset({"get", "list", "fetch", "search", "retrieve", "read", "query"})

_MAX_VALUE_CHARS = 60
_MAX_LIST_VALUES = 3
_MAX_TITLE_CHARS = 90
_MAX_SCHEMA_EXTRAS = 3  # required arguments shown beyond the spec's own fields


@dataclass(frozen=True)
class CitationField:
    """One piece of call information a citation shows, and how to render it.

    slots maps a template placeholder to the keys that can fill it, written normalized - lowercase and without
    separators - so "fromDate", "from_date" and "FROM-DATE" are all `fromdate`. Matching is on the whole key,
    not a substring, so "updatedAt" is never taken for the period.
    templates are tried in order and the first whose placeholders all have a value wins, so a field still
    renders when only part of it resolved ("from 2025-01-01" when no end date came back).
    title_templates do the same for the short reference title; empty means: use templates.
    kind selects both the formatting and the check a value has to pass: text | date | number.
    """

    label: str
    slots: Mapping[str, tuple[str, ...]]
    templates: tuple[str, ...]
    title_templates: tuple[str, ...] = ()
    kind: str = "text"
    in_title: bool = False


@dataclass(frozen=True)
class ResolvedField:
    """One field of the spec that this call could fill."""

    label: str
    text: str
    title_text: str
    in_title: bool


@dataclass(frozen=True)
class CallDescriptor:
    """What one call can say about itself: its tool, its connector, and the fields that resolved."""

    tool: str
    connector: str = ""
    fields: tuple[ResolvedField, ...] = ()


def normalize_key(key: Any) -> str:
    """Key as the spec writes it: lowercase, no separators."""
    return _SEPARATORS.sub("", str(key).lower())


def _is_scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) and str(value).strip() != ""


def _is_scalar_list(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and bool(value) and all(_is_scalar(item) for item in value)


def _usable(value: Any) -> bool:
    return _is_scalar(value) or _is_scalar_list(value)


def _scalar_map(data: Any) -> dict[str, Any]:
    """Usable values of a dict by normalized key: its own first, then those of the containers named above."""
    if not isinstance(data, dict):
        return {}
    flat: dict[str, Any] = {}
    for key, value in data.items():
        if _usable(value):
            flat.setdefault(normalize_key(key), value)
    for key, value in data.items():
        if isinstance(value, dict) and normalize_key(key) in _RESPONSE_CONTAINERS:
            for inner_key, inner_value in value.items():
                if _usable(inner_value):
                    flat.setdefault(normalize_key(inner_key), inner_value)
    return flat


def _schema_defaults(input_schema: Mapping[str, Any] | None) -> dict[str, Any]:
    """The defaults the tool's own JSON schema declares, by normalized property name."""
    properties = (input_schema or {}).get("properties")
    if not isinstance(properties, dict):
        return {}
    defaults: dict[str, Any] = {}
    for name, spec in properties.items():
        if isinstance(spec, dict) and _usable(spec.get("default")):
            defaults.setdefault(normalize_key(name), spec["default"])
    return defaults


def _format_value(value: Any, kind: str) -> str:
    if _is_scalar_list(value):
        items = [_format_value(item, kind) for item in value]
        text = ", ".join(items[:_MAX_LIST_VALUES])
        if len(items) > _MAX_LIST_VALUES:
            text = f"{text} +{len(items) - _MAX_LIST_VALUES} more"
    elif kind == "date":
        stamp = str(value).strip()
        match = _ISO_DATE.match(stamp)  # "2025-03-31T00:00:00Z" is shown as the day it names
        text = match.group(0) if match else stamp
    elif kind == "number" and isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value).strip()
    return text if len(text) <= _MAX_VALUE_CHARS else text[: _MAX_VALUE_CHARS - 3].rstrip() + "..."


def _accepted(kind: str, text: str) -> bool:
    """Whether a value is the kind of thing its field asks for; a key can be named like one and hold another."""
    if kind == "date":
        return bool(_DATE_LIKE.match(text))
    if kind == "number":
        return bool(_NUMBER_LIKE.match(text))
    return True


def _render(templates: Sequence[str], values: Mapping[str, str]) -> str:
    """The first template whose placeholders all have a value; "" when none does."""
    for template in templates:
        names = _PLACEHOLDER.findall(template)
        if names and all(values.get(name) for name in names):
            return template.format(**values)
    return ""


def _resolve(spec: CitationField, sources: Sequence[Mapping[str, Any]]) -> tuple[dict[str, str], set[str]]:
    """Each slot's value, from the first source holding one of its keys with a value the field accepts.

    Returns the values and the keys they came from, so the schema fallback below does not say it all again.
    """
    values: dict[str, str] = {}
    matched: set[str] = set()
    for slot, keys in spec.slots.items():
        aliases = [normalize_key(key) for key in keys]
        for source in sources:
            for alias in aliases:
                if alias not in source:
                    continue
                text = _format_value(source[alias], spec.kind)
                if text and _accepted(spec.kind, text):
                    values[slot] = text
                    matched.add(alias)
                    break
            if slot in values:
                break
    return values, matched


def _humanize(name: str) -> str:
    """A schema property name as words: "custodyAccountRef" -> "Custody account ref"."""
    words = _WORD_SPLIT.sub(" ", _CAMEL.sub(r"\1 \2", str(name))).split()
    if not words:
        return str(name)
    text = " ".join("ID" if word.lower() == "id" else word.lower() for word in words)
    return text[:1].upper() + text[1:]


def _schema_extras(
    input_schema: Mapping[str, Any] | None,
    sources: Sequence[Mapping[str, Any]],
    used: set[str],
    limit: int = _MAX_SCHEMA_EXTRAS,
) -> list[ResolvedField]:
    """The call's required arguments that no field of the spec already shows.

    An argument the tool marks required is what the call is about - the account a portfolio tool is asked
    for - so it belongs in the reference whatever that tool happens to call it, which is the one thing a
    fixed key list cannot know in advance. The label is the schema's own `title`, else the name read as words.
    """
    schema = input_schema or {}
    required, properties = schema.get("required"), schema.get("properties")
    if not isinstance(required, list) or not isinstance(properties, dict):
        return []
    extras: list[ResolvedField] = []
    for name in required:
        if len(extras) >= limit:
            break
        key = normalize_key(name)
        if not key or key in used:
            continue
        value = next((source[key] for source in sources if key in source), None)
        text = _format_value(value, "text") if value is not None else ""
        if not text:
            continue
        used.add(key)
        spec = properties.get(name) if isinstance(properties.get(name), dict) else {}
        label = str(spec.get("title") or "").strip() or _humanize(name)
        extras.append(ResolvedField(label=label, text=text, title_text=text, in_title=True))
    return extras


def clean_tool_name(tool_name: str, connector: str = "") -> str:
    """The tool name as a reference should show it: no server namespace, no leading verb.

    "portfolio_analytics_get_performance" from the "Portfolio Analytics" connector reads "Performance".
    """
    parts = [part for part in _WORD_SPLIT.split(tool_name) if part]
    if not parts:
        return tool_name
    connector_words = {part.lower() for part in _WORD_SPLIT.split(connector) if part}
    while len(parts) > 1 and parts[0].lower() in connector_words:
        parts.pop(0)
    while len(parts) > 1 and parts[0].lower() in _VERB_PREFIXES:
        parts.pop(0)
    text = " ".join(parts)
    return text[:1].upper() + text[1:]


def describe_call(
    *,
    tool_name: str,
    connector: str = "",
    arguments: Mapping[str, Any] | None = None,
    response: Any = None,
    input_schema: Mapping[str, Any] | None = None,
    fields: Sequence[CitationField] = (),
) -> CallDescriptor:
    """Describe one call with the fields of `fields` its own values can fill, in the spec's order.

    The spec comes first because it is the curated part; the required arguments it did not account for follow.
    """
    sources = (_scalar_map(response), _scalar_map(arguments), _schema_defaults(input_schema))
    resolved: list[ResolvedField] = []
    used: set[str] = set()
    for spec in fields:
        values, matched = _resolve(spec, sources)
        text = _render(spec.templates, values)
        if not text:
            continue
        used |= matched
        resolved.append(
            ResolvedField(
                label=spec.label,
                text=text,
                title_text=_render(spec.title_templates or spec.templates, values) or text,
                in_title=spec.in_title,
            )
        )
    resolved += _schema_extras(input_schema, sources, used)
    return CallDescriptor(tool=clean_tool_name(tool_name, connector), connector=connector, fields=tuple(resolved))


def format_title(descriptor: CallDescriptor, *, max_chars: int = _MAX_TITLE_CHARS) -> str:
    """The reference title: the tool, then the in_title fields that still fit, in spec order.

    "Performance - PF-10023 - 2025-01-01>2025-03-31". Fields are added whole or not at all, so a title is
    never cut through a date.
    """
    title, shown = descriptor.tool, []
    for field in descriptor.fields:
        if not field.in_title:
            continue
        candidate = f"{descriptor.tool} — " + " · ".join([*shown, field.title_text])
        if len(candidate) > max_chars:
            break
        shown.append(field.title_text)
        title = candidate
    return title


def format_card(descriptor: CallDescriptor, *, fallback: str = "") -> str:
    """One line naming the call and every field that resolved; `fallback` is appended when none did.

    One line on purpose: this text is the citation preview and is also what the final answer's prompt lists
    per reference (app/services/citations.py build_reference_context), one reference per line.
    """
    head = f"Tool: {descriptor.tool}" + (f" ({descriptor.connector})" if descriptor.connector else "")
    parts = [head, *(f"{field.label}: {field.text}" for field in descriptor.fields)]
    if not descriptor.fields and fallback.strip():
        parts.append(" ".join(fallback.split()))
    return " · ".join(parts)
