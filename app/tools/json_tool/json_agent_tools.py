"""The nine tools the LLM can call, and the toolbox that runs them.

Part 2 of the agent core.  Everything here is built on ``json_agent_data.py``:
this file adds the *operations* on the data, the argument models that check
what the LLM sent, and one object that owns them all.

What is inside, in order:

1.  ``Row`` / ``collect_rows`` and the where / compute / sort engine shared
    by ``query_records``, ``aggregate`` and ``join_records``.
2.  Tool arguments - pydantic models that both check what the LLM sent and
    become the tool definitions it reads.
3.  Search ranking - how a term is scored against the index.
4.  ``ToolSpec`` / ``build_tool_definitions`` - the tool registry.
5.  ``ToolBox`` - holds the datasets, runs a tool by name and keeps every
    result in the evidence store.
6.  Small helpers used by the tools above.

The nine tools are grouped by the kind of work they do, and the prompt
teaches that order: discover (``get_schema``, ``search``), fetch
(``get_values``), analyse (``query_records``, ``aggregate``,
``join_records``), compute (``calculate``), finish (``final_answer``).
``next_step`` is the ninth: a control tool that never touches the data and
only carries the model's next-phase decision.

Only ``pydantic`` is required.
"""

from __future__ import annotations

import math
import re
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

try:  # as a package: json_agent_module.json_agent_tools
    from .json_agent_data import (
        COMPARISON_OPS,
        IDENTITY_FIELDS,
        MISSING,
        Dataset,
        DataStore,
        JsonAgentConfig,
        PageInfo,
        PathElement,
        SafeExpression,
        SchemaNode,
        SearchIndex,
        ToolFailure,
        ToolIssue,
        ToolResult,
        ToolStats,
        compact_json,
        compare_values,
        estimate_tokens,
        field_label,
        get_field,
        is_keyed_collection,
        normalise_text,
        number_out,
        parse_date,
        path_text,
        plain_fields,
        render_schema,
        resolve_path,
        schema_node_at,
        shape_value,
        short_tokens,
        to_number,
        type_name,
    )
except ImportError:  # the core files dropped into a folder of their own
    from json_agent_data import (  # type: ignore[no-redef]
        COMPARISON_OPS,
        IDENTITY_FIELDS,
        MISSING,
        Dataset,
        DataStore,
        JsonAgentConfig,
        PageInfo,
        PathElement,
        SafeExpression,
        SchemaNode,
        SearchIndex,
        ToolFailure,
        ToolIssue,
        ToolResult,
        ToolStats,
        compact_json,
        compare_values,
        estimate_tokens,
        field_label,
        get_field,
        is_keyed_collection,
        normalise_text,
        number_out,
        parse_date,
        path_text,
        plain_fields,
        render_schema,
        resolve_path,
        schema_node_at,
        shape_value,
        short_tokens,
        to_number,
        type_name,
    )

__all__ = [
    "ToolBox",
    "ToolSpec",
    "TOOL_SPECS",
    "TOOL_NAMES",
    "TOOL_BY_NAME",
    "DATA_TOOLS",
    "CONTROL_TOOLS",
    "build_tool_definitions",
    "Row",
    "collect_rows",
    "parse_where",
    "row_matches",
    "apply_compute",
    "sort_rows",
    "SortSpec",
    "Condition",
    "WhereGroup",
    "FilterReport",
]

# ---------------------------------------------------------------------------
# 1. Records: rows, filters, computed fields and sorting
# ---------------------------------------------------------------------------


@dataclass
class Row:
    """One record plus where it came from.

    ``meta`` holds the extra fields the LLM can use in conditions and output:
    ``_key`` (key in a keyed collection), ``_index`` (position in a list),
    ``_parent_key`` (the record this one sits under) and ``_path``.
    """

    record: Any
    meta: dict[str, Any]
    computed: dict[str, Any]

    def value(self, field: Any) -> Any:
        """Read a field: computed first, then the meta fields, then the record."""
        label = field_label(field)
        if label in self.computed:
            return self.computed[label]
        if label in self.meta:
            return self.meta[label]
        return get_field(self.record, field)


def collect_rows(dataset: Dataset, path: Sequence[Any], notes: list[str] | None = None) -> list[Row]:
    """Read the records a tool should work on.

    ``path`` may point at a list of objects, at a keyed collection, or use
    wildcards such as ``["*", "<field>", "*"]`` to flatten nested lists.
    Each row also carries the id fields (``client_id``, ``portfolioId``) of the
    records it sits in, so a holding reached through clients and portfolios
    can be filtered and grouped per client or per portfolio.

    ``notes`` gets a line when the path had to be read forgivingly (see
    :func:`resolve_path`), so the model learns what it was really given.
    """
    rows = _collect_rows(dataset, path, notes)
    cache: dict[tuple, dict] = {}
    for row in rows:
        for name, value in _parent_ids(dataset.data, row.meta["_path"][:-1], cache).items():
            if not (isinstance(row.record, dict) and name in row.record):
                row.meta.setdefault(name, value)
    return rows


def _parent_ids(data: Any, path: Sequence[Any], cache: dict) -> dict:
    """The id fields of every object along ``path``; the nearest one wins a clash.

    An element is followed the way ``_step_into`` followed it, so an index of a list written as text ("0", as a
    model writes it) is an index here too.  Anything that still cannot be followed ends the walk: the ids of the
    records above a row are an extra, never a reason to fail the call.
    """
    key = tuple(path)
    if key not in cache:
        ids: dict[str, Any] = {}
        node = data
        for element in path:
            if isinstance(node, list) and isinstance(element, str) and element.lstrip("-").isdigit():
                element = int(element)
            try:
                node = node[element]
            except (KeyError, IndexError, TypeError):
                break
            if isinstance(node, dict):
                ids.update((name, value) for name, value in node.items() if _is_id_field(name) and not isinstance(value, (dict, list)))
        cache[key] = ids
    return cache[key]


def _is_id_field(name: Any) -> bool:
    """``client_id`` or ``clientId``; not ``paid`` or ``valid``."""
    return isinstance(name, str) and len(name) > 2 and (name.casefold().endswith("_id") or name.endswith("Id"))


def _collect_rows(dataset: Dataset, path: Sequence[Any], notes: list[str] | None = None) -> list[Row]:
    """The records at ``path``, with their ``_key`` / ``_index`` / ``_path``."""
    found = resolve_path(dataset.data, list(path), notes=notes)
    rows: list[Row] = []

    if len(found) == 1 and not any(element == "*" for element in path):
        concrete, value = found[0]
        if isinstance(value, list):
            for index, item in enumerate(value):
                rows.append(Row(item, _meta(concrete + [index], index=index), {}))
            return rows
        if isinstance(value, dict):
            if is_keyed_collection(value) or all(isinstance(item, dict) for item in value.values()):
                for key, item in value.items():
                    rows.append(Row(item, _meta(concrete + [key], key=key), {}))
                return rows
            # A single object is one record.
            return [Row(value, _meta(concrete), {})]
        raise ToolFailure(
            "not_a_collection",
            f"{path_text(concrete)} holds a {type_name(value)}, not records",
            hint="point 'path' at a list of objects, a keyed collection, or use \"*\"",
        )

    for concrete, value in found:
        if isinstance(value, dict):
            rows.append(Row(value, _meta(concrete), {}))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    rows.append(Row(item, _meta(concrete + [index], index=index), {}))
    if not rows:
        raise ToolFailure(
            "wildcard_no_match",
            f"{path_text(list(path))} matched no records",
            hint="check the shape with get_schema; a wildcard path must end at objects",
        )
    return rows


def _meta(concrete: Sequence[Any], key: Any = None, index: int | None = None) -> dict[str, Any]:
    """Build the ``_key`` / ``_index`` / ``_parent_key`` / ``_path`` fields of a row."""
    path = list(concrete)
    meta: dict[str, Any] = {"_path": path}
    if key is not None:
        meta["_key"] = key
    elif path and isinstance(path[-1], str):
        meta["_key"] = path[-1]
    if index is not None:
        meta["_index"] = index
    elif path and isinstance(path[-1], int):
        meta["_index"] = path[-1]
    parents = [element for element in path[:-1] if isinstance(element, str)]
    if parents:
        meta["_parent_key"] = parents[0]
    return meta


# --- where / compute / sort, shared by query_records, aggregate and join ---


class Condition(BaseModel):
    """One filter: ``{"field": "<field>", "op": "<op>", "value": "<value>"}``."""

    model_config = ConfigDict(extra="forbid")

    field: str | list[PathElement]
    op: Literal[COMPARISON_OPS] = "=="  # type: ignore[valid-type]
    value: Any = None
    case_sensitive: bool = False


class WhereGroup(BaseModel):
    """``{"all": [...]}`` (every condition) or ``{"any": [...]}`` (at least one)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    all_: list["Condition | WhereGroup"] | None = Field(None, alias="all")
    any_: list["Condition | WhereGroup"] | None = Field(None, alias="any")


WhereGroup.model_rebuild()


def parse_where(where: Any) -> WhereGroup | Condition | None:
    """Check the ``where`` argument and give a clear error when it is malformed."""
    if where is None:
        return None
    if not isinstance(where, dict):
        raise ToolFailure(
            "invalid_argument",
            "'where' must be an object",
            hint='use {"all": [{"field": "<field>", "op": "<op>", "value": "<value>"}]} or {"any": [...]}',
        )
    try:
        if "all" in where or "any" in where:
            return WhereGroup.model_validate(where)
        return Condition.model_validate(where)
    except Exception as exc:
        raise ToolFailure(
            "invalid_argument",
            f"'where' is not valid: {exc}",
            hint='shape: {"all": [{"field": "<field>", "op": "<op>", "value": "<value>"}]}; '
            "operators: " + ", ".join(COMPARISON_OPS),
        ) from exc


def resolve_relative_dates(
    where: WhereGroup | Condition | None, rows: Sequence[Row], today: date | None, notes: list[str]
) -> WhereGroup | Condition | None:
    """Turn every ``last_days`` condition into two plain date conditions.

    "The last 30 days" is the 30 days ending today - or, when the data stops
    earlier, the 30 days ending on the latest date in that field - both ends
    included.  Python works the dates out: the model counted them wrong
    (Oct 1 - 29 for "the last 30 days" of data ending Oct 29).  A note says
    which dates were used, so the answer can state them.
    """
    if where is None:
        return None
    if isinstance(where, Condition):
        return _last_days(where, rows, today, notes) if where.op == "last_days" else where
    group: dict[str, Any] = {}
    if where.all_ is not None:
        group["all"] = [resolve_relative_dates(item, rows, today, notes) for item in where.all_]
    if where.any_ is not None:
        group["any"] = [resolve_relative_dates(item, rows, today, notes) for item in where.any_]
    return WhereGroup.model_validate(group) if group else where


def _last_days(condition: Condition, rows: Sequence[Row], today: date | None, notes: list[str]) -> WhereGroup:
    label = field_label(condition.field)
    try:
        days = int(condition.value)
    except (TypeError, ValueError):
        days = 0
    if days < 1:
        raise ToolFailure(
            "invalid_argument",
            f"'last_days' needs a whole number of days, not {condition.value!r}",
            hint='e.g. {"field": "<date field>", "op": "last_days", "value": 30}',
        )
    found = [parse_date(row.value(condition.field)) for row in rows]
    dates = [value for value in found if value is not None]
    if not dates:
        raise ToolFailure(
            "not_a_date",
            f"{label!r} holds no ISO dates (YYYY-MM-DD) to count {days} days back from",
            hint="check the field name and its values with get_schema",
        )
    latest = max(dates).date()
    end = min(today, latest) if today else latest
    start = end - timedelta(days=days - 1)
    note = f"the last {days} days of {label!r} are {start} to {end}, both included"
    if today and latest < today:
        note += f" - the data ends on {latest}, before today ({today}), so the {days} days ending on {latest} were used"
    if note not in notes:
        notes.append(note)
    return WhereGroup.model_validate(
        {
            "all": [
                {"field": condition.field, "op": ">=", "value": start.isoformat()},
                {"field": condition.field, "op": "<", "value": (end + timedelta(days=1)).isoformat()},
            ]
        }
    )


class FilterReport:
    """Counts and skipped values collected while filtering.

    Every analysis tool reports these back, so an answer can say how many
    rows it actually used and which ones it had to skip.
    """

    def __init__(self) -> None:
        self.issues: dict[tuple[str, str], ToolIssue] = {}
        # field -> the currencies its values named ("₹5", "INR 5", "$5"), so a
        # total over several currencies is caught even with no currency field.
        self.currencies: dict[str, set[str]] = {}

    def add(self, code: str, field: str, example: dict) -> None:
        key = (code, field)
        issue = self.issues.get(key)
        if issue is None:
            issue = ToolIssue(code=code, field=field)
            self.issues[key] = issue
        issue.add_example(example)

    def as_list(self) -> list[ToolIssue]:
        return list(self.issues.values())


def row_matches(row: Row, where: WhereGroup | Condition | None, report: FilterReport) -> bool:
    """Does this row pass the filter?  Values that cannot be compared are reported."""
    if where is None:
        return True
    if isinstance(where, Condition):
        value = row.value(where.field)
        outcome = compare_values(value, where.op, where.value, where.case_sensitive)
        if outcome.status != "ok":
            code = "field_missing" if outcome.status == "missing" else "type_mismatch"
            report.add(
                code,
                field_label(where.field),
                {
                    "path": row.meta.get("_path"),
                    "value": None if value is MISSING else _example_snippet(value),
                    "reason": outcome.note or outcome.status,
                },
            )
        return outcome.matched
    if where.all_ is not None:
        return all(row_matches(row, item, report) for item in where.all_)
    if where.any_ is not None:
        return any(row_matches(row, item, report) for item in where.any_)
    return True


def _example_snippet(value: Any) -> Any:
    """A short, printable version of a value for an issue example."""
    if isinstance(value, str):
        return value if len(value) <= 60 else value[:57] + "..."
    if isinstance(value, dict):
        return {"_type": "object", "_keys": len(value)}
    if isinstance(value, list):
        return {"_type": "list", "_items": len(value)}
    return value


def apply_compute(rows: list[Row], compute: Mapping[str, str] | None, report: FilterReport) -> None:
    """Add calculated fields to every row.

    A row where the expression cannot run (missing field, text instead of a
    number, division by zero) gets ``None`` for that field and is reported in
    ``issues`` - it never stops the whole call.
    """
    if not compute:
        return
    expressions = {alias: SafeExpression(source) for alias, source in compute.items()}
    for alias, expression in expressions.items():
        for row in rows:
            variables: dict[str, Any] = {}
            for name in expression.names:
                value = row.value(name)
                variables[name] = None if value is MISSING else value
            try:
                result = expression.evaluate(variables)
            except ToolFailure as failure:
                row.computed[alias] = None
                report.add(failure.code, alias, {
                    "path": row.meta.get("_path"),
                    "reason": failure.message,
                })
                continue
            row.computed[alias] = number_out(result, prefer_int=result == result.to_integral_value())


class SortSpec(BaseModel):
    """One sort key: ``{"field": "<field or alias>", "order": "desc"}``."""

    model_config = ConfigDict(extra="forbid")

    field: str
    order: Literal["asc", "desc"] = "asc"


def sort_rows(rows: list[Row], sort: Sequence[SortSpec] | None) -> list[Row]:
    """Sort rows, newest key last, with missing values always at the end."""
    if not sort:
        return rows
    ordered = list(rows)
    for spec in reversed(list(sort)):
        reverse = spec.order == "desc"
        ordered.sort(key=lambda row: _sort_key(row.value(spec.field), reverse), reverse=reverse)
    return ordered


_EPOCH = datetime(1970, 1, 1)


def _sort_key(value: Any, reverse: bool) -> tuple:
    """Sort numbers as numbers, dates as dates, text as text; nulls last."""
    if value is MISSING or value is None or (isinstance(value, float) and math.isnan(value)):
        # The first element pushes missing values to the end in both directions.
        return (1 if not reverse else -1, 0, "")
    number = to_number(value)
    if number.status == "ok":
        return (0, float(number.value), "")
    parsed = parse_date(value)
    if parsed is not None:
        # Seconds from 1970 worked out by hand: datetime.timestamp() raises
        # on Windows for any date before 1970, such as a date of birth.
        return (0, (parsed - _EPOCH).total_seconds(), "")
    return (0, 0.0, normalise_text(value))


# ---------------------------------------------------------------------------
# 2. Tool arguments
# ---------------------------------------------------------------------------
#
# These models do two jobs: they check what the LLM sent *before* anything
# runs, so a malformed call costs one turn instead of raising, and they are
# turned into the tool definitions the LLM reads.
#
# WARNING: every docstring and every ``Field(description=...)`` below is
# copied into the JSON schema that is sent to the model.  Editing this text
# changes what the model is told and can change its answers, so treat it as
# prompt text, not as developer documentation.  In particular, keep the
# ``<slot>`` placeholders: a realistic-looking example field name teaches
# the model a field that may not exist in the data it is actually given,
# and it will copy it.


class GetSchemaArgs(BaseModel):
    """Arguments of ``get_schema``."""

    model_config = ConfigDict(extra="forbid")

    dataset: str | None = Field(None, description="Dataset name. Leave out when there is only one.")
    path: list[PathElement] = Field(default_factory=list, description='Where to look, as a list of keys and indexes. Empty means the whole dataset.')
    depth: int = Field(3, ge=1, le=10, description="How many levels to show.")


class SearchArgs(BaseModel):
    """Arguments of ``search``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    terms: list[str] = Field(..., min_length=1, description="Words to look for: the question's word, its synonyms, and the forms a field may be named with (abbreviations, snake_case, camelCase). Any one of them can match.")
    dataset: str | None = Field(None, description="Dataset name. Leave out to search all of them.")
    under_path: list[PathElement] = Field(default_factory=list, description="Only search below this path.")
    match_in: Literal["keys", "values", "both"] = Field("both", description="Match field names, values, or both.")
    mode: Literal["exact", "contains", "fuzzy", "auto"] = Field("auto", description="auto tries exact, then contains, then fuzzy.")
    min_score: int = Field(80, ge=0, le=100, description="Fuzzy threshold, 0-100.")
    return_: Literal["path", "value", "record", "parent"] = Field(
        "record",
        alias="return",
        description="How much data comes back: path (just where), value (the matched value), record (the whole nearest record, default), parent (the object around the match).",
    )
    fields: list[str] | None = Field(None, description='Only these fields of each record, instead of the whole record.')
    depth: int = Field(1, ge=0, le=6, description="How deep nested parts of the returned data are expanded.")
    limit: int = Field(10, ge=1, le=200, description="How many records to return.")
    offset: int = Field(0, ge=0, description="Skip this many records (paging).")

    @field_validator("terms", mode="before")
    @classmethod
    def _one_term(cls, value: Any) -> Any:
        """A single word sent as text means a list of one word."""
        return [value] if isinstance(value, str) else value


class ValueRequest(BaseModel):
    """One path to fetch inside ``get_values``."""

    model_config = ConfigDict(extra="forbid")

    dataset: str | None = Field(None, description="Dataset name. Leave out when there is only one.")
    path: list[PathElement] = Field(..., description='Path as a list of keys and indexes. "*" means every key or item, -1 means the last one.')
    fields: list[str] | None = Field(None, description="Only these fields of the value.")
    depth: int = Field(2, ge=0, le=6, description="Nested parts deeper than this come back as a short stub.")
    offset: int = Field(0, ge=0, description="For lists: skip this many items.")
    limit: int = Field(50, ge=1, le=500, description="For lists: how many items to return.")
    max_chars: int | None = Field(
        None,
        ge=50,
        le=50_000,
        description="Longest text shown whole; longer text ends in '... (+N chars)'. Raise it to read a long text completely.",
    )


class GetValuesArgs(BaseModel):
    """Arguments of ``get_values``.  Several requests in one call run together."""

    model_config = ConfigDict(extra="forbid")

    requests: list[ValueRequest] = Field(..., min_length=1, description="One or more paths to fetch in this single call.")

    @model_validator(mode="before")
    @classmethod
    def _accept_one_request(cls, data: Any) -> Any:
        """Also accept a single request written straight at the top level.

        Models often send ``{"path": [...]}`` instead of
        ``{"requests": [{"path": [...]}]}``.  Both mean the same thing, so we
        take either rather than spending a turn on the correction.

        The same goes for settings shared by every request: a call like
        ``{"dataset": "Sales", "requests": [{"path": ...}, {"path": ...}]}``
        reads naturally and was the most common tool error in testing, so a
        top-level ``dataset`` / ``depth`` / ``limit`` / ``offset`` / ``fields``
        is pushed down into each request that does not set its own.
        """
        if not isinstance(data, dict):
            return data
        if "requests" not in data and ("path" in data or "dataset" in data):
            return {"requests": [data]}
        requests = data.get("requests")
        if isinstance(requests, dict):
            requests = [requests]
        if not isinstance(requests, list):
            return data

        shared = {
            key: data[key]
            for key in ("dataset", "depth", "limit", "offset", "fields", "max_chars")
            if key in data and data[key] is not None
        }
        if not shared:
            return data
        merged = [
            {**shared, **item} if isinstance(item, dict) else item
            for item in requests
        ]
        return {"requests": merged}


class QueryRecordsArgs(BaseModel):
    """Arguments of ``query_records``."""

    model_config = ConfigDict(extra="forbid")

    dataset: str | None = Field(None, description="Dataset name. Leave out when there is only one.")
    path: list[PathElement] = Field(
        default_factory=list,
        description='Where the records are: a list, a keyed collection, or a wildcard path '
        'such as ["*", "<field>", "*"] to flatten a list inside every record.',
    )
    where: dict | None = Field(
        None,
        description='Filter: {"all": [{"field": "<field>", "op": "<op>", "value": "<value>"}]} for every '
        'condition, {"any": [...]} for at least one. Groups can be nested. '
        "Operators: == != > >= < <= in not_in contains not_contains starts_with ends_with between exists not_exists is_null not_null, "
        'and last_days ({"field": "<date field>", "op": "last_days", "value": 30}: the last 30 days, worked out for you).',
    )
    compute: dict[str, str] | None = Field(
        None,
        description='Fields worked out per record: {"<alias>": "<arithmetic over the fields of that record>"}.',
    )
    select: list[str] | None = Field(None, description="Only these fields in the result (computed fields included).")
    sort: list[SortSpec] | None = Field(None, description='Sorting: [{"field": "<field or alias>", "order": "desc"}]. With limit this gives top-N.')
    limit: int = Field(50, ge=1, le=500, description="How many rows to return.")
    offset: int = Field(0, ge=0, description="Skip this many rows (paging).")
    depth: int = Field(1, ge=0, le=6, description="How deep nested values of each row are expanded; deeper parts come back as a short stub.")
    save_as: str | None = Field(
        None,
        description="Keep the rows in memory under this name so later calls can use them as a dataset. "
        "When you set limit or offset only those rows are kept (a top-N stays N); otherwise every matching row.",
    )


class Metric(BaseModel):
    """One number to work out in ``aggregate``."""

    model_config = ConfigDict(extra="forbid")

    op: Literal["count", "count_distinct", "distinct", "sum", "avg", "min", "max", "median", "value_counts"]
    field: str | None = Field(None, description="Field to work on. Not needed for count.")
    expr: str | None = Field(None, description='Arithmetic over the fields of each record, instead of one field.')
    alias: str | None = Field(None, description="Name of this number in the result.")
    where: dict | None = Field(
        None,
        description="Only the records that also pass this filter count toward this metric (same shape as "
        "the main where), e.g. how many meet a condition, beside a count of all of them.",
    )
    percent_of_total: bool = Field(
        False,
        description="count or sum with group_by: also give each group's share of the total over all groups, "
        "in % (as <alias>_pct), and that total. value_counts: each value's share, in %.",
    )


class AggregateArgs(BaseModel):
    """Arguments of ``aggregate``."""

    model_config = ConfigDict(extra="forbid")

    dataset: str | None = None
    path: list[PathElement] = Field(default_factory=list, description="Where the records are (same rules as query_records).")
    metrics: list[Metric] = Field(..., min_length=1, description="The numbers to work out.")
    where: dict | None = Field(None, description="Same filter shape as query_records.")
    group_by: list[str] | None = Field(None, description='Group the records by these fields first, then work out the metrics per group.')
    compute: dict[str, str] | None = Field(
        None,
        description='Arithmetic over the metric aliases, per group (or over the single result), after the '
        'metrics: {"<alias>": "<metric alias> / <metric alias> * 100"} for a ratio, rate or percentage. '
        "Sort can use these aliases.",
    )
    sort: list[SortSpec] | None = Field(None, description="Sort the groups, e.g. by a metric alias.")
    limit: int | None = Field(None, ge=1, le=500, description="Keep only this many groups (top-N after sorting).")
    offset: int = Field(0, ge=0, description="Skip this many groups, after sorting (paging).")


class JoinSide(BaseModel):
    """One side of a join."""

    model_config = ConfigDict(extra="forbid")

    dataset: str | None = None
    path: list[PathElement] = Field(default_factory=list, description="Where the records are.")
    key: str = Field(..., description='Field to match on. Use "_key" for the key of a keyed collection.')


class JoinRecordsArgs(BaseModel):
    """Arguments of ``join_records``."""

    model_config = ConfigDict(extra="forbid")

    left: JoinSide
    right: JoinSide
    how: Literal["inner", "left"] = Field("inner", description="inner keeps matched rows only; left keeps every left row.")
    select: list[str] | None = None
    compute: dict[str, str] | None = None
    where: dict | None = None
    sort: list[SortSpec] | None = None
    limit: int = Field(50, ge=1, le=500)
    offset: int = Field(0, ge=0)
    depth: int = Field(1, ge=0, le=6, description="How deep nested values of each row are expanded.")
    save_as: str | None = Field(
        None,
        description="Keep the joined rows in memory under this name. With limit or offset set, only those rows are kept.",
    )


class CalculateArgs(BaseModel):
    """Arguments of ``calculate``."""

    model_config = ConfigDict(extra="forbid")

    expression: str = Field(..., description='Arithmetic over the names in "variables", e.g. "(a - b) / b * 100". '
        'Allowed: + - * / // % ** and abs round min max sum avg sqrt.')
    variables: dict[str, Any] = Field(default_factory=dict, description='One entry per name used in the expression, each a number a tool returned.')


class KeyValue(BaseModel):
    """One labelled number or fact in the final answer."""

    model_config = ConfigDict(extra="forbid")

    label: str
    value: Any = None


class CalculationRef(BaseModel):
    """One calculation the answer relies on."""

    model_config = ConfigDict(extra="forbid")

    description: str
    tool_call_id: str | None = Field(None, description="The result id (R3) or tool call id that produced it.")


class EvidenceRef(BaseModel):
    """Where a value in the answer came from."""

    model_config = ConfigDict(extra="forbid")

    dataset: str | None = None
    path: list[PathElement] = Field(default_factory=list)


class Unavailable(BaseModel):
    """Something the question asked for that the data does not have."""

    model_config = ConfigDict(extra="forbid")

    what: str
    reason: str


class Listing(BaseModel):
    """Rows of a list for Python to write into the answer as a table."""

    model_config = ConfigDict(extra="forbid")

    result_ids: list[str] = Field(..., min_length=1, description="The query_records results (R ids) that hold the rows, in order - every page of the list.")
    fields: list[str] = Field(..., min_length=1, description="The fields to show, in column order.")
    headers: list[str] | None = Field(None, description="Column titles, one per field. The field names when left out.")


class FinalAnswerArgs(BaseModel):
    """Arguments of ``final_answer``: the structured end of the run."""

    model_config = ConfigDict(extra="forbid")

    answer: str = Field(..., description="The answer for the user, in Markdown: the explanation, the figures, and a table where the formatting rules call for one.")
    key_values: list[KeyValue] | None = Field(None, description="The main numbers, each with a label.")
    calculations: list[CalculationRef] | None = Field(None, description="How the numbers were worked out.")
    evidence: list[EvidenceRef] | None = Field(None, description="Dataset and path of each value you used.")
    assumptions: list[str] | None = Field(None, description="Anything you had to assume.")
    unavailable: list[Unavailable] | None = Field(None, description="What could not be answered, and why.")
    listing: Listing | None = Field(
        None,
        description="A list of more than 20 records: Python writes these rows as a table where the answer says "
        "{{listing}} - up to the row limit, with the total - so you do not write them yourself.",
    )

    @field_validator("assumptions", mode="before")
    @classmethod
    def _assumptions_as_text(cls, value: Any) -> Any:
        """An assumption sent as an object is kept as its text, not refused."""
        if isinstance(value, list):
            return [item if isinstance(item, str) else compact_json(item) for item in value]
        return value


class PlanTask(BaseModel):
    """One task for a sub-agent: which datasets it gets and what it should find out."""

    model_config = ConfigDict(extra="forbid")

    id: str
    datasets: list[str] = Field(..., min_length=1, description="Datasets this task needs.")
    sub_question: str
    depends_on: list[str] = Field(default_factory=list, description="Task ids whose findings this task needs first.")


class NextStepArgs(BaseModel):
    """Arguments of ``next_step``: the thought and the phase that should come next."""

    model_config = ConfigDict(extra="forbid")

    thought: str = Field(..., description="One line: why you are doing this.")
    next_phase: Literal["work", "delegate", "compact", "consolidate", "finish"] = Field(
        ..., description="What should happen after this reply."
    )
    plan: list[PlanTask] | None = Field(None, description="Required with delegate: the tasks to split the question into.")
    keep: list[str] | None = Field(None, description="Required with compact: result ids (R3, R7) that must stay in full.")


# ---------------------------------------------------------------------------
# 3. Search ranking
# ---------------------------------------------------------------------------


@dataclass
class _Match:
    """One index entry that matched, with its best score."""

    score: int
    match_type: str
    terms: list[str]


def _score_term(index: SearchIndex, term: str, args: SearchArgs) -> dict[int, tuple[int, str]]:
    """Find the index positions that match one term.

    Ranking: exact value 100, exact key 95, contains 85, then the fuzzy score.
    In ``auto`` mode the stages are tried in that order and the first stage
    that finds something wins, so a clear hit is never buried under fuzzy noise.
    """
    wanted = normalise_text(term)
    if not wanted:
        return {}
    hits: dict[int, tuple[int, str]] = {}

    def keep(position: int, score: int, kind: str) -> None:
        if args.match_in == "keys" and index.entries[position].kind != "key":
            return
        if args.match_in == "values" and index.entries[position].kind != "value":
            return
        current = hits.get(position)
        if current is None or score > current[0]:
            hits[position] = (score, kind)

    # Stage 1: exact text, exact key words, and the same number written differently.
    for position in index.by_text.get(wanted, ()):
        entry = index.entries[position]
        keep(position, 100 if entry.kind == "value" else 95, "exact_value" if entry.kind == "value" else "exact_key")
    for position in index.by_words.get(wanted, ()):
        keep(position, 95, "exact_key")
    number = to_number(term)
    if number.status == "ok":
        for position in index.by_number.get(number.value, ()):
            keep(position, 100, "exact_value")
    if args.mode == "exact" or (hits and args.mode == "auto"):
        return hits

    # Stage 2: the term appears inside the text.
    if args.mode in ("auto", "contains"):
        for text, positions in list(index.by_text.items()) + list(index.by_words.items()):
            if wanted in text:
                for position in positions:
                    keep(position, 85, "contains")
        if args.mode == "contains" or hits:
            return hits

    # Stage 3: fuzzy, over distinct texts only, and never for very short terms.
    if len(term) >= 3:
        pool = list(set(index.by_text) | set(index.by_words))
        for text, score in _fuzzy(wanted, pool, args.min_score):
            for position in list(index.by_text.get(text, [])) + list(index.by_words.get(text, [])):
                keep(position, score, "fuzzy")
    return hits


def _fuzzy(wanted: str, pool: Sequence[str], min_score: int) -> list[tuple[str, int]]:
    """Fuzzy match with rapidfuzz, or difflib when it is not installed."""
    # Very short candidates ("IT", "5") score far too high against any word,
    # so they are left out of fuzzy matching, as short terms are.
    pool = [text for text in pool if len(text) >= 3]
    if not pool:
        return []
    try:
        from rapidfuzz import process, fuzz

        found = process.extract(wanted, pool, scorer=fuzz.WRatio, limit=50, score_cutoff=min_score)
        return [(match[0], int(match[1])) for match in found]
    except Exception:
        import difflib

        close = difflib.get_close_matches(wanted, list(pool), n=50, cutoff=min_score / 100)
        return [(text, int(difflib.SequenceMatcher(None, wanted, text).ratio() * 100)) for text in close]


def _pattern_of(index: SearchIndex, path: tuple) -> list[str]:
    """Generalise a path: list indexes and collection keys become ``*``.

    The LLM reads the pattern to learn where this kind of value lives, so
    it can fetch the rest with one wildcard path instead of many searches.
    """
    pattern: list[str] = []
    for cut, element in enumerate(path):
        parent = path[:cut]
        if index.container_kind.get(parent) in ("list", "keyed"):
            pattern.append("*")
        else:
            pattern.append(str(element))
    return pattern


def _identity_of(record: Any, key: Any = None) -> dict:
    """The identifying fields of a record: its key, its id fields, then name / symbol / ...."""
    out: dict[str, Any] = {}
    if key is not None:
        out["key"] = key
    if isinstance(record, dict):
        # client_id / portfolioId say whose a match is; the key alone is only a position.
        out.update(
            (str(name), value)
            for name, value in record.items()
            if _is_id_field(name) and not isinstance(value, (dict, list))
        )
        for name in IDENTITY_FIELDS:
            for actual in record:
                if str(actual).casefold() == name and not isinstance(record[actual], (dict, list)):
                    out[str(actual)] = record[actual]
                    break
            if len(out) >= 3:
                break
    return out


def _context_of(data: Any, index: SearchIndex, record_path: tuple) -> list[dict]:
    """Who the record belongs to, without sending the surrounding data."""
    context: list[dict] = []
    for cut in range(1, len(record_path)):
        candidate = record_path[:cut]
        parent = candidate[:-1]
        if index.container_kind.get(parent) not in ("list", "keyed"):
            continue
        try:
            value = resolve_path(data, list(candidate))[0][1]
        except ToolFailure:  # pragma: no cover - the path came from the index
            continue
        if not isinstance(value, dict):
            continue
        identity = _identity_of(value, candidate[-1])
        if identity:
            context.append({"path": list(candidate), **identity})
    return context


# ---------------------------------------------------------------------------
# 4. The toolbox: one object that owns the data and runs the tools
# ---------------------------------------------------------------------------


@dataclass
class ToolSpec:
    """One entry of the tool registry.

    ``control`` marks the two tools that never touch the data (``final_answer``
    and ``next_step``): they only carry the LLM's decision, and the agent loop
    reads them instead of running them.
    """

    name: str
    args_model: type[BaseModel]
    method: str | None = None
    control: bool = False


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("get_schema", GetSchemaArgs, "tool_get_schema"),
    ToolSpec("search", SearchArgs, "tool_search"),
    ToolSpec("get_values", GetValuesArgs, "tool_get_values"),
    ToolSpec("query_records", QueryRecordsArgs, "tool_query_records"),
    ToolSpec("aggregate", AggregateArgs, "tool_aggregate"),
    ToolSpec("join_records", JoinRecordsArgs, "tool_join_records"),
    ToolSpec("calculate", CalculateArgs, "tool_calculate"),
    ToolSpec("final_answer", FinalAnswerArgs, None, control=True),
    ToolSpec("next_step", NextStepArgs, None, control=True),
)

TOOL_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in TOOL_SPECS}
TOOL_NAMES: tuple[str, ...] = tuple(spec.name for spec in TOOL_SPECS)
DATA_TOOLS: tuple[str, ...] = tuple(spec.name for spec in TOOL_SPECS if not spec.control)
# final_answer and next_step: the model's decisions, written as tool calls.
# Nothing runs for them, so they are never counted as tool executions.
CONTROL_TOOLS: tuple[str, ...] = tuple(spec.name for spec in TOOL_SPECS if spec.control)


def _strip_schema(schema: Any) -> Any:
    """Remove the parts of a JSON schema the LLM does not need (saves tokens)."""
    if isinstance(schema, dict):
        return {
            key: _strip_schema(value)
            for key, value in schema.items()
            if key not in ("title", "additionalProperties")
        }
    if isinstance(schema, list):
        return [_strip_schema(item) for item in schema]
    return schema


def _inline_refs(schema: dict) -> dict:
    """Put ``$defs`` straight into the schema, so no ``$ref`` is left.

    Some providers handle ``$ref`` badly.  Our models are not recursive, so
    every reference can simply be replaced by what it points at.
    """
    defs = schema.get("$defs", {})

    def walk(node: Any, seen: tuple[str, ...]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.split("/")[-1]
                if name in seen or name not in defs:  # pragma: no cover - would be a cycle
                    return {"type": "object"}
                target = walk(defs[name], seen + (name,))
                extra = {key: value for key, value in node.items() if key != "$ref"}
                return {**target, **extra}
            return {key: walk(value, seen) for key, value in node.items() if key != "$defs"}
        if isinstance(node, list):
            return [walk(item, seen) for item in node]
        return node

    return walk({key: value for key, value in schema.items() if key != "$defs"}, ())


def build_tool_definitions(descriptions: Mapping[str, str] | None = None) -> list[dict]:
    """Build the tool list the LLM sees, in the OpenAI function format.

    The text of each description comes from ``json_agent_prompts.py`` (plan
    F2), so all wording lives in one file.  When no description is given, the
    argument model's own docstring is used.

    Args:
        descriptions: tool name -> description text.

    Returns:
        A list of ``{"type": "function", "function": {...}}`` dicts.  The list
        is the same on every call of a run, which is what keeps prompt caching
        working: the provider only serves a cached prefix when the start of
        the prompt is byte-identical to the previous call.
    """
    definitions = []
    for name in TOOL_NAMES:
        spec = TOOL_BY_NAME[name]
        schema = _inline_refs(spec.args_model.model_json_schema())
        schema = _strip_schema(schema)
        schema.setdefault("type", "object")
        description = (descriptions or {}).get(name) or (spec.args_model.__doc__ or name).strip()
        definitions.append(
            {
                "type": "function",
                "function": {"name": name, "description": description, "parameters": schema},
            }
        )
    return definitions


class ToolBox:
    """Holds the datasets and runs the tools.

    One toolbox belongs to one agent run.  It keeps every result in the
    evidence store under an id (``R1``, ``R2``, ...), and that copy is never
    shrunk, so the final answer can always be checked against it.  That
    stored copy is what makes ``result.verified`` possible: every number in
    the answer has to appear in some result the tools actually produced.

    Example:
        >>> box = ToolBox({"clients": {"C1": {"units": 5}}})
        >>> box.run("get_values", {"requests": [{"path": ["C1", "units"]}]}).data
        {'values': [{'dataset': 'clients', 'path': ['C1', 'units'], 'value': 5}]}
    """

    def __init__(self, datasets: Mapping[str, Any], config: JsonAgentConfig | None = None):
        self.config = config or JsonAgentConfig()
        self.store = DataStore(datasets, self.config)
        self.evidence: dict[str, dict] = {}
        self._results = 0
        self._decisions = 0
        # Today (UTC) as the agent tells the model; set at the start of a run.
        # Used by the "last_days" filter.  None: the end of the data is used.
        self.today: date | None = None
        # Mixed-unit calls already refused once, so the second try goes through.
        self._unit_blocked: set[str] = set()
        # Tool calls of one reply run in parallel threads, so handing
        # out result ids and storing results must not be interrupted half way.
        self._lock = threading.Lock()

    # -- dataset information for the prompt -------------------------------

    def schema_blocks(self, token_budget: int | None = None) -> str:
        """The schema summary of every dataset, inside the token budget."""
        budget = token_budget if token_budget is not None else self.config.schema_token_budget
        datasets = list(self.store.datasets.values())
        share = max(200, budget // max(1, len(datasets)))
        return "\n\n".join(dataset.schema_text(token_budget=share) for dataset in datasets)

    def dataset_catalog(self) -> str:
        """Dataset cards with the totals already added up by Python.

        The LLM is never asked to add sizes together, because in testing it got
        that arithmetic wrong.
        """
        datasets = list(self.store.datasets.values())
        share = max(200, self.config.schema_token_budget // max(1, len(datasets)))
        schema_tokens = {dataset.name: estimate_tokens(dataset.schema_text(token_budget=share)) for dataset in datasets}
        total_schema = sum(schema_tokens.values())
        total_data = sum(dataset.whole_tokens for dataset in datasets)
        header = (
            f"{len(datasets)} dataset(s) | all schemas together: {short_tokens(total_schema)} tokens"
            f" | whole data of all datasets: {short_tokens(total_data)} tokens"
        )
        lines = [dataset.card(schema_tokens[dataset.name]) for dataset in datasets]
        return "\n".join([header, *lines])

    def dataset_facts(self) -> list[dict]:
        """Dataset sizes reported in ``result.debug.datasets``."""
        facts = []
        for dataset in self.store.datasets.values():
            fact = {
                "name": dataset.name,
                "records": dataset.record_count(),
                "est_tokens_if_sent_whole": dataset.whole_tokens,
                "source": dataset.source,
            }
            if dataset.removed:
                fact["removed_before_run"] = dataset.removed
            facts.append(fact)
        return facts

    # -- running a tool ----------------------------------------------------

    def run(self, name: str, raw_args: Any) -> ToolResult:
        """Check the arguments, run the tool, and return one :class:`ToolResult`.

        Nothing raises out of here.  A bad tool name, bad arguments, a bad path
        or a bug in our own code all come back as ``ok: false`` with a code, a
        message and a hint, which is what the LLM needs in order to fix its
        next call.
        """
        spec = TOOL_BY_NAME.get(name)
        if spec is None:
            return self._failed(
                name,
                ToolFailure(
                    "unknown_tool",
                    f"there is no tool called {name!r}",
                    hint="tools: " + ", ".join(TOOL_NAMES),
                ),
                raw_args,
            )

        if not isinstance(raw_args, dict):
            return self._failed(
                name,
                ToolFailure(
                    "invalid_argument",
                    f"arguments of {name} must be an object, got {type(raw_args).__name__}",
                    hint=self._argument_hint(spec),
                ),
                raw_args,
            )

        # A number just outside its range is clamped rather than refused, so a
        # call like limit=999 still returns data in the same turn.
        raw_args, repairs = repair_args(spec.args_model, raw_args)

        try:
            args = spec.args_model.model_validate(raw_args)
        except Exception as exc:
            return self._failed(
                name,
                ToolFailure(
                    "invalid_argument",
                    f"the arguments of {name} are not valid: {_short_validation_error(exc)}",
                    hint=self._argument_hint(spec),
                ),
                raw_args,
            )

        if spec.control:
            result = ToolResult(ok=True, tool=name, data=args.model_dump(exclude_none=True, by_alias=True))
            return self._store(name, raw_args, result)

        try:
            result = getattr(self, spec.method)(args)
            if repairs:
                result.notes = (result.notes or []) + repairs
        except ToolFailure as failure:
            return self._failed(name, failure, raw_args)
        except Exception as exc:  # a bug in our code, not the LLM's fault
            import traceback

            failure = ToolFailure(
                "internal_error",
                f"internal error in tool {name}: {type(exc).__name__}",
                hint="try a different approach or a smaller request",
                details={"traceback": traceback.format_exc(limit=8)},
            )
            return self._failed(name, failure, raw_args)

        return self._store(name, raw_args, result)

    # -- storing results ---------------------------------------------------

    def _store(self, name: str, raw_args: Any, result: ToolResult) -> ToolResult:
        """Give the result an id, keep the full copy, and return what the LLM gets.

        Tool results are R1, R2, ...; the model's decisions (``next_step``,
        ``final_answer``) are D1, D2, ... - numbered with the results, they
        left gaps in the R ids of the data a log or a citation points to.
        """
        spec = TOOL_BY_NAME.get(name)
        with self._lock:
            if spec is not None and spec.control:
                self._decisions += 1
                result.result_id = f"D{self._decisions}"
            else:
                self._results += 1
                result.result_id = f"R{self._results}"
            self.evidence[result.result_id] = {"tool": name, "args": raw_args, "result": result}
        return self._fit(result)

    def _failed(self, name: str, failure: ToolFailure, raw_args: Any) -> ToolResult:
        extra = self._dataset_in_path_hint(raw_args)
        if extra:
            failure.hint = f"{failure.hint}; {extra}" if failure.hint else extra
        result = ToolResult(ok=False, tool=name, error=failure.as_error())
        return self._store(name, raw_args, result)

    def _first_unit_block(self, dataset: str | None, field: str) -> bool:
        """Refuse a mixed-unit call once, then get out of the way.

        The point is to redirect the model to the right column, not to trap it:
        if it comes back for the same field anyway it may have a reason we
        cannot see, and a tool that keeps saying no just burns the run.  The
        warning still travels with the result.
        """
        key = f"{dataset or ''}|{str(field).casefold()}"
        with self._lock:
            if key in self._unit_blocked:
                return False
            self._unit_blocked.add(key)
            return True

    def _dataset_in_path_hint(self, raw_args: Any) -> str | None:
        """Spot a dataset name used as the first step of ``path``.

        After ``save_as`` the model tends to write ``path: ["my_saved_rows"]``
        instead of ``dataset: "my_saved_rows", path: ["*"]``.  The plain path
        error ("a list needs a number here") does not point at the real
        mistake, so the real one is added.
        """
        if not isinstance(raw_args, dict):
            return None
        path = raw_args.get("path")
        if not isinstance(path, list) or not path or not isinstance(path[0], str):
            return None
        first = path[0]
        if first == "*" or first not in self.store.names:
            return None
        if raw_args.get("dataset") == first:
            return None
        return f"{first!r} is a dataset, not a step inside one: pass dataset={first!r} with path=['*']"

    def _fit(self, result: ToolResult) -> ToolResult:
        """Keep what goes to the LLM under ``max_tool_result_tokens``.

        Rows are dropped from the end and the paging information is corrected,
        with a note, so the LLM knows there is more and can ask for it.  At
        least one item always stays.  The full copy stays in the evidence store.
        """
        limit = self.config.max_tool_result_tokens
        if estimate_tokens(result.for_llm()) <= limit:
            return result

        shrunk = result.model_copy(deep=True)
        data = shrunk.data
        rows = None
        if isinstance(data, dict):
            for key in ("rows", "values", "matches", "groups"):
                if isinstance(data.get(key), list):
                    rows = key
                    break
        if rows and data[rows]:
            full = list(data[rows])
            before = len(full)

            def fits(count: int) -> bool:
                data[rows] = full[:count]
                return estimate_tokens(shrunk.for_llm()) <= limit

            # The longest prefix that fits, found by halving rather than by
            # re-measuring the whole result once per dropped row.
            low, high = 1, before
            while low < high:
                middle = (low + high + 1) // 2
                if fits(middle):
                    low = middle
                else:
                    high = middle - 1
            fits(low)
            items = data[rows]
            dropped = full[low:]
            notes: list[str] = []
            if estimate_tokens(shrunk.for_llm()) > limit:
                # Even one item is too big: show it with its nested parts as
                # stubs rather than an empty list, which reads like "no data".
                items[0], _ = shape_value(items[0], 1, max_text=self.config.max_text_chars)
                notes.append("the item shown has its nested parts as stubs; fetch them with get_values")
            kept = len(items)
            if shrunk.tool == "get_values":
                # Each item is one request, not a page of one list: say which
                # paths were left out, because 'offset' cannot bring them back.
                if dropped:
                    paths = [item.get("path") for item in dropped if isinstance(item, dict)]
                    notes.insert(
                        0,
                        f"result was too large, so {len(dropped)} of {before} requested path(s) were left out: "
                        f"{compact_json(paths[:10])}; ask for them in a separate call",
                    )
            else:
                page = shrunk.page
                offset = page.offset if page else 0
                total = page.total if page else before
                next_offset = offset + kept if offset + kept < total else None
                shrunk.page = PageInfo(total=total, offset=offset, limit=kept, next_offset=next_offset)
                for key, value in (("returned", kept), ("next_offset", next_offset)):
                    if key in data:
                        data[key] = value
                if dropped:
                    notes.insert(
                        0,
                        f"result was too large, so only {kept} of {total} items are shown; "
                        f"ask for the next page with 'offset' ({next_offset}), or narrow the request",
                    )
            shrunk.notes = (shrunk.notes or []) + notes
            return shrunk

        if isinstance(data, dict) and isinstance(data.get("schema"), str):
            # A schema is text: keep whole lines from the top, never cut mid-line.
            lines = data["schema"].splitlines()
            low, high = 1, len(lines)
            while low < high:
                middle = (low + high + 1) // 2
                data["schema"] = "\n".join(lines[:middle])
                if estimate_tokens(shrunk.for_llm()) <= limit:
                    low = middle
                else:
                    high = middle - 1
            data["schema"] = "\n".join(lines[:low])
            shrunk.notes = (shrunk.notes or []) + [
                "the schema was too large and is cut at the end; call get_schema on a deeper path, "
                "or with a smaller depth, for the rest"
            ]
            return shrunk

        shrunk.data, _ = shape_value(shrunk.data, 1, max_text=self.config.max_text_chars)
        shrunk.notes = (shrunk.notes or []) + [
            "result was too large, so nested parts are shown as stubs; fetch them with get_values"
        ]
        return shrunk

    def _argument_hint(self, spec: ToolSpec) -> str:
        """A short list of the arguments a tool expects, used in error hints."""
        schema = _inline_refs(spec.args_model.model_json_schema())
        required = set(schema.get("required", []))
        parts = []
        for name, field in (schema.get("properties") or {}).items():
            kind = field.get("type") or ("one of " + "/".join(str(item) for item in field.get("enum", [])) if field.get("enum") else "value")
            parts.append(f"{name}{'*' if name in required else ''}: {kind}")
        return f"{spec.name} takes " + ", ".join(parts) + " (* = required)"

    # -- T1: get_schema ----------------------------------------------------

    def tool_get_schema(self, args: GetSchemaArgs) -> ToolResult:
        """Show the structure of a dataset or of one part of it."""
        dataset = self.store.get(args.dataset)
        root = dataset.full_schema
        # The schema text writes list items as [*] and collection entries as
        # {*}; a model that copies those into a path means "any item".
        path = ["*" if element in ("[*]", "{*}") else element for element in args.path]
        node = root if not path else schema_node_at(root, path)
        if node is None:
            raise ToolFailure(
                "path_not_found",
                f"{path_text(args.path)} is not part of dataset {dataset.name!r}",
                hint="call get_schema without a path to see the whole shape, or search for the field name",
            )
        title = f'dataset "{dataset.name}"' + (f" at {path_text(args.path)}" if args.path else "")
        text = render_schema(node, title, max_depth=args.depth, token_budget=self.config.max_tool_result_tokens)
        notes = None
        if _crosses_collection(root, path):
            notes = [
                "this shape is merged over every entry of the collection(s) in the path, "
                "so counts and ranges cover all of them, not only this one"
            ]
        return ToolResult(ok=True, tool="get_schema", data={"schema": text}, notes=notes)

    # -- T2: search --------------------------------------------------------

    def tool_search(self, args: SearchArgs) -> ToolResult:
        """Find where something is and return its data in the same call.

        Returning the matching record with the match is what usually saves a
        follow-up fetch, and it never sends the whole surrounding tree.
        """
        datasets = [self.store.get(args.dataset)] if args.dataset else list(self.store.datasets.values())
        notes: list[str] = []
        groups: dict[tuple[str, tuple], dict] = {}
        patterns: Counter = Counter()
        total_hits = 0

        for dataset in datasets:
            index = dataset.index
            if index.truncated and dataset.name not in notes:
                notes.append(f"the search index of '{dataset.name}' hit its size limit, so results may be partial")

            prefixes: list[tuple] | None = None
            if args.under_path:
                prefixes = [tuple(found) for found, _ in resolve_path(dataset.data, args.under_path)]

            hits: dict[int, _Match] = {}
            for term in args.terms:
                for position, (score, kind) in _score_term(index, term, args).items():
                    entry = index.entries[position]
                    if prefixes is not None and not any(entry.path[: len(prefix)] == prefix for prefix in prefixes):
                        continue
                    match = hits.get(position)
                    if match is None:
                        hits[position] = _Match(score, kind, [term])
                    else:
                        if term not in match.terms:
                            match.terms.append(term)
                        if score > match.score:
                            match.score, match.match_type = score, kind

            total_hits += len(hits)
            for position, match in hits.items():
                entry = index.entries[position]
                patterns[tuple(_pattern_of(index, entry.path))] += 1
                record_path = index.record_path(entry.path)
                key = (dataset.name, record_path)
                group = groups.setdefault(
                    key, {"score": 0, "match_type": "", "terms": [], "matched": []}
                )
                if match.score > group["score"]:
                    group["score"], group["match_type"] = match.score, match.match_type
                for term in match.terms:
                    if term not in group["terms"]:
                        group["terms"].append(term)
                group["matched"].append(
                    {"path": list(entry.path), "value": _example_snippet(entry.value), "kind": entry.kind}
                )

        if not groups:
            return ToolResult(
                ok=True,
                tool="search",
                data={"total_matches": 0, "total_records": 0, "returned": 0, "matches": [], "patterns": []},
                notes=[
                    "nothing matched. Try the forms a field name would use (abbreviations, short codes), "
                    "synonyms, mode='fuzzy', or look at the schema with get_schema"
                ],
            )

        ordered = sorted(groups.items(), key=lambda item: (-item[1]["score"], len(item[0][1])))
        total_records = len(ordered)
        page = ordered[args.offset : args.offset + args.limit]

        matches = []
        for (dataset_name, record_path), group in page:
            dataset = self.store.datasets[dataset_name]
            entry: dict[str, Any] = {
                "score": group["score"],
                "match_type": group["match_type"],
                "terms": group["terms"],
                "matched": [
                    {"path": item["path"], "value": item["value"]} for item in group["matched"][:5]
                ],
            }
            if len(self.store.datasets) > 1:
                entry["dataset"] = dataset_name
            entry["record_path"] = list(record_path)
            if args.return_ != "path":
                entry.update(self._search_payload(dataset, args, record_path, group["matched"]))
            context = _context_of(dataset.data, dataset.index, record_path)
            if context:
                entry["context"] = context
            matches.append(entry)

        if matches and all(entry["match_type"] == "fuzzy" for entry in matches):
            notes.append(
                "only fuzzy matches were found, so these may not be what you meant; "
                "check the field names in the schema before using them"
            )
        pattern_rows = [
            {"pattern": list(pattern), "count": count}
            for pattern, count in patterns.most_common(5)
            if count > 1
        ]
        if total_records > args.offset + len(page):
            notes.append(
                f"{total_records} records matched; {len(page)} are shown. "
                "Use 'offset' for more, or query_records on the pattern below to get them all"
            )

        data = {
            "total_matches": total_hits,
            "total_records": total_records,
            "returned": len(matches),
            "next_offset": args.offset + len(page) if args.offset + len(page) < total_records else None,
            "matches": matches,
            "patterns": pattern_rows,
        }
        return ToolResult(
            ok=True,
            tool="search",
            data=data,
            page=PageInfo(
                total=total_records,
                offset=args.offset,
                limit=args.limit,
                next_offset=args.offset + len(page) if args.offset + len(page) < total_records else None,
            ),
            notes=notes or None,
        )

    def _search_payload(self, dataset: Dataset, args: SearchArgs, record_path: tuple, matched: list[dict]) -> dict:
        """The data that travels back with one match, inside its size cap."""
        depth = max(1, args.depth)
        max_text = self.config.max_text_chars
        if args.return_ == "value":
            values = []
            for item in matched[:5]:
                try:
                    value = resolve_path(dataset.data, item["path"])[0][1]
                except ToolFailure:  # pragma: no cover - the path came from the index
                    continue
                shaped, _ = shape_value(value, depth, max_text=max_text)
                values.append({"path": item["path"], "value": shaped})
            return {"values": values}

        target = record_path if args.return_ == "record" else tuple(matched[0]["path"][:-1])
        try:
            record = resolve_path(dataset.data, list(target))[0][1]
        except ToolFailure:  # pragma: no cover - the path came from the index
            return {}

        fields = args.fields or (plain_fields(record) if isinstance(record, dict) else None)
        shaped, trimmed = shape_value(record, depth, fields, max_text)
        if estimate_tokens(shaped) > self.config.search_record_tokens:
            shaped, _ = shape_value(record, 1, fields, max_text)
            trimmed = True
        payload: dict[str, Any] = {"record" if args.return_ == "record" else "parent": shaped}
        if trimmed:
            payload["trimmed"] = True
        return payload

    # -- T3: get_values ----------------------------------------------------

    def tool_get_values(self, args: GetValuesArgs) -> ToolResult:
        """Fetch the values at one or many paths."""
        values: list[dict] = []
        missing: list[dict] = []
        notes: list[str] = []
        # The floor is a whole small record, not a fragment of one: below about
        # a thousand tokens every item of a realistic record is dropped.
        share = max(1000, self.config.max_tool_result_tokens // len(args.requests))

        for request in args.requests:
            try:
                dataset = self.store.get(request.dataset)
            except ToolFailure as failure:
                missing.append({"path": request.path, "reason": failure.message})
                continue

            branch_problems: list[dict] = []
            try:
                found = resolve_path(dataset.data, request.path, missing=branch_problems, notes=notes)
            except ToolFailure as failure:
                missing.append(
                    {
                        "dataset": dataset.name,
                        "path": request.path,
                        "reason": failure.message,
                        "hint": failure.hint,
                    }
                )
                continue
            for problem in branch_problems:
                missing.append({"dataset": dataset.name, "path": problem["path"], "reason": problem["reason"]})

            max_text = request.max_chars or self.config.max_text_chars
            wildcard = any(element == "*" for element in request.path)
            if wildcard or len(found) > 1:
                total = len(found)
                window = found[request.offset : request.offset + request.limit]
                items, fit_note = _fit_window(
                    window,
                    lambda pair, d: {"path": pair[0], "value": shape_value(pair[1], d, request.fields, max_text)[0]},
                    request.depth,
                    share,
                )
                if fit_note:
                    notes.append(f"{dataset.name} {path_text(request.path)}: {fit_note}")
                entry: dict[str, Any] = {
                    "dataset": dataset.name,
                    "path": request.path,
                    "total": total,
                    "offset": request.offset,
                    "returned": len(items),
                    "next_offset": _next_offset(request.offset, len(items), total),
                    "values": items,
                }
                values.append(entry)
                continue

            concrete, value = found[0]
            if isinstance(value, list):
                total = len(value)
                window = value[request.offset : request.offset + request.limit]
                # An item of a list is shaped one level shallower: the list
                # itself already used one level of the requested depth.
                shaped_items, fit_note = _fit_window(
                    window,
                    lambda item, d: shape_value(item, d, request.fields, max_text)[0],
                    max(0, request.depth - 1),
                    share,
                )
                if fit_note:
                    notes.append(f"{dataset.name} {path_text(request.path)}: {fit_note}")
                values.append(
                    {
                        "dataset": dataset.name,
                        "path": list(concrete),
                        "total": total,
                        "offset": request.offset,
                        "returned": len(shaped_items),
                        "next_offset": _next_offset(request.offset, len(shaped_items), total),
                        "value": shaped_items,
                    }
                )
                continue

            shaped, trimmed = shape_value(value, request.depth, request.fields, max_text)
            entry = {"dataset": dataset.name, "path": list(concrete), "value": shaped}
            if trimmed:
                entry["trimmed"] = True
            values.append(entry)

        if not values and missing:
            first = missing[0]
            raise ToolFailure(
                "path_not_found",
                f"none of the paths could be read. First problem: {first.get('reason')}",
                hint=first.get("hint") or "check the shape with get_schema",
                details={"missing": missing[:5]},
            )

        data: dict[str, Any] = {"values": values}
        if missing:
            data["missing"] = missing[:20]
            notes.append(f"{len(missing)} path(s) could not be read; see 'missing'")
        # Two lists read from the same records get lined up by position, which
        # is where a name ends up next to another record's figure.
        patterns = [_record_pattern(request.path) for request in args.requests]
        shared = list(dict.fromkeys(pattern for pattern in patterns if pattern and patterns.count(pattern) > 1))
        if shared:
            notes.append(
                f"several requests read fields of the same records ({', '.join(path_text(list(p)) for p in shared)}): "
                "to keep each record's names and figures together, use query_records on that path with "
                "select (dotted names for nested fields) - never line separate lists up by position"
            )
        return ToolResult(ok=True, tool="get_values", data=data, notes=notes or None)

    # -- T4: query_records -------------------------------------------------

    def tool_query_records(self, args: QueryRecordsArgs) -> ToolResult:
        """Filter, calculate, sort and pick fields over records."""
        dataset = self.store.get(args.dataset)
        path_notes: list[str] = []
        rows = collect_rows(dataset, args.path, path_notes)
        report = FilterReport()
        where = resolve_relative_dates(parse_where(args.where), rows, self.today, path_notes)

        matched = [row for row in rows if row_matches(row, where, report)]
        apply_compute(matched, args.compute, report)
        ordered = sort_rows(matched, args.sort)

        total = len(ordered)
        window = ordered[args.offset : args.offset + args.limit]
        out_rows = [self._project(row, args.select, args.depth) for row in window]

        notes: list[str] = list(path_notes)
        if not matched and rows:
            notes.append("no record matched the filter; check the field names and values in the schema")
            # Say what the field really contains, so a near-miss on a name is
            # fixed on the next call instead of being read as "not in the data".
            notes.extend(near_value_notes(rows, where))
        # "The largest invoice" is a ranking, and ranking a raw amount across
        # currencies picks the wrong record just as surely as summing it does.
        mix_notes, blockers = unit_mix_notes(matched, (), args.sort)
        if blockers and self._first_unit_block(args.dataset, blockers[0][0]):
            field, unit_field, better = blockers[0]
            raise ToolFailure(
                "invalid_argument",
                f"sorting by {field!r} would rank rows that are in different {unit_field!r} "
                "values against each other, so the top row would be the wrong record",
                # Not "filter to one unit": for "the largest of all" that quietly
                # answers a smaller question and returns the wrong record.
                hint=f"sort by {better!r}, which is already on one basis, so rows in different "
                f"{unit_field} values can be compared",
                details={"field": field, "unit_field": unit_field, "use_instead": better},
            )
        notes.extend(mix_notes)
        if args.save_as:
            notes.append(self._save_rows(args, ordered, window, total))

        return ToolResult(
            ok=True,
            tool="query_records",
            data={"rows": out_rows},
            stats=ToolStats(rows_total=len(rows), rows_matched=total),
            issues=report.as_list() or None,
            page=PageInfo(
                total=total,
                offset=args.offset,
                limit=args.limit,
                next_offset=_next_offset(args.offset, len(window), total),
            ),
            notes=notes or None,
        )

    def _save_rows(self, args: Any, ordered: list[Row], window: list[Row], total: int) -> str:
        """Keep the rows of a query or join as a dataset, and say exactly which.

        An explicit limit or offset means the caller chose those rows ("the top
        5"), so only they are kept; otherwise every matching row is.  Values are
        kept whole - no stubs, no shortened text - so a later call on the saved
        rows sees what the data holds, not what one page showed.
        """
        windowed = bool({"limit", "offset"} & args.model_fields_set)
        chosen = window if windowed else ordered
        self.store.save(args.save_as, [self._record(row, args.select) for row in chosen])
        if windowed and chosen:
            which = f"rows {args.offset + 1}-{args.offset + len(chosen)} of the {total} that matched"
        elif windowed:
            which = f"none: offset {args.offset} is past the {total} that matched"
        else:
            which = f"all {total} matching row(s)"
        return f"{len(chosen)} row(s) kept in memory as dataset '{args.save_as}' ({which}); later calls can use it with dataset='{args.save_as}'"

    def _record(self, row: Row, select: Sequence[str] | None) -> dict:
        """The row as a plain dict: the chosen fields, or everything useful by default."""
        out: dict[str, Any] = {}
        if select:
            for name in select:
                value = row.value(name)
                if value is not MISSING:
                    out[field_label(name)] = value
            # The ids of the records above stay with every row, so rows from
            # many clients or portfolios are never told apart by position.
            out.update((key, value) for key, value in row.meta.items() if not key.startswith("_") and key not in out)
            return out
        out.update((key, value) for key, value in row.meta.items() if key != "_path")
        if isinstance(row.record, dict):
            out.update((str(key), value) for key, value in row.record.items())
        else:
            out["value"] = row.record
        out.update(row.computed)
        return out

    def _project(self, row: Row, select: Sequence[str] | None, depth: int = 1) -> dict:
        """The output row: :meth:`_record`, with nested parts past ``depth`` as stubs."""
        return {
            key: shape_value(value, depth, max_text=self.config.max_text_chars)[0]
            for key, value in self._record(row, select).items()
        }

    # -- T5: aggregate -----------------------------------------------------

    def tool_aggregate(self, args: AggregateArgs) -> ToolResult:
        """count / sum / avg / min / max / median / distinct, with group-by."""
        dataset = self.store.get(args.dataset)
        path_notes: list[str] = []
        rows = collect_rows(dataset, args.path, path_notes)
        report = FilterReport()
        where = resolve_relative_dates(parse_where(args.where), rows, self.today, path_notes)
        matched = [row for row in rows if row_matches(row, where, report)]

        groups: dict[tuple, list[Row]] = {}
        shown: dict[tuple, tuple] = {}
        spellings: dict[str, dict[Any, set[str]]] = {}
        if args.group_by:
            for name in args.group_by:
                if matched and all(row.value(name) is MISSING for row in matched):
                    raise ToolFailure(
                        "field_missing",
                        f"no record has the field {field_label(name)!r}, so grouping would give one empty group",
                        hint="fields here: " + ", ".join(_row_fields(matched[0])),
                    )
            for row in matched:
                values = [row.value(name) for name in args.group_by]
                # "Equity", "equity" and "Equity " are one group, as they are
                # one value to a filter and to a join; the first spelling seen
                # is the one shown.
                key = tuple(_group_identity(value) for value in values)
                groups.setdefault(key, []).append(row)
                shown.setdefault(key, tuple(_group_display(value) for value in values))
                for name, identity, value in zip(args.group_by, key, values):
                    if isinstance(value, str):
                        spellings.setdefault(field_label(name), {}).setdefault(identity, set()).add(value)
        else:
            groups[()] = matched

        # A metric's own filter is checked once, before any group runs, so a
        # malformed one fails the call instead of every group in turn.
        metric_wheres = [
            resolve_relative_dates(parse_where(metric.where), rows, self.today, path_notes) for metric in args.metrics
        ]
        used = missing_values = invalid_values = 0
        numeric_rows_seen = 0  # rows that reached a numeric metric, after its own filter
        results: list[dict] = []
        for key, group_rows in groups.items():
            entry: dict[str, Any] = {}
            if args.group_by:
                for name, value in zip(args.group_by, shown[key]):
                    entry[field_label(name)] = value
                entry["count"] = len(group_rows)
            for metric, metric_where in zip(args.metrics, metric_wheres):
                alias = metric.alias or _metric_alias(metric)
                metric_rows = group_rows
                if metric_where is not None:
                    metric_rows = [row for row in group_rows if row_matches(row, metric_where, report)]
                value, counts = _run_metric(metric, metric_rows, report)
                entry[alias] = value
                if metric.op in _NUMERIC_OPS:
                    numeric_rows_seen += len(metric_rows)
                if metric.op != "count":
                    # 'count' counts rows, not values, so it stays out of the
                    # value counters that tell the LLM how complete the data was.
                    used += counts[0]
                    missing_values += counts[1]
                    invalid_values += counts[2]
            results.append(entry)

        notes: list[str] = list(path_notes)
        totals = _add_shares(results, args, notes)
        _compute_over_metrics(results, args, report)

        needs_numbers = any(metric.op in _NUMERIC_OPS for metric in args.metrics)
        if needs_numbers and used == 0 and matched and numeric_rows_seen:
            field = next((metric.field or metric.expr for metric in args.metrics if metric.field or metric.expr), None)
            examples = _value_examples(matched, field) if field else []
            raise ToolFailure(
                "no_valid_values",
                f"no usable numbers for {field!r}"
                + (f"; the values look like: {', '.join(examples)}" if examples else ""),
                hint="check the field name in the schema, or use a different field / op",
                details={"rows_matched": len(matched), "values_missing": missing_values, "values_invalid": invalid_values},
            )

        if not matched and rows:
            notes.append("no record matched the filter, so there is nothing to aggregate")
            notes.extend(near_value_notes(rows, where))
        for label, found in report.currencies.items():
            if len(found) > 1:
                notes.append(
                    f"the values of {label!r} name different currencies ({', '.join(sorted(found))}), so a total, "
                    "average or ranking over them mixes currencies; filter to one currency, or report each separately"
                )
        for label, variants in spellings.items():
            merged = [sorted(forms) for forms in variants.values() if len(forms) > 1]
            if merged:
                examples = "; ".join(" / ".join(repr(form) for form in forms[:3]) for forms in merged[:3])
                notes.append(
                    f"{label!r} values that differ only in case, spacing or number format were grouped together: {examples}"
                )
        mix_notes, blockers = unit_mix_notes(matched, args.metrics, group_by=args.group_by)
        if blockers and self._first_unit_block(args.dataset, blockers[0][0]):
            field, unit_field, better = blockers[0]
            raise ToolFailure(
                "invalid_argument",
                f"{field!r} cannot be totalled across these rows: they are in "
                f"{len(set(str(row.value(unit_field)) for row in matched if row.value(unit_field) is not MISSING))} "
                f"different {unit_field!r} values, so the result would mix units",
                hint=f"use {better!r}, which is already on one basis, or add {unit_field!r} to group_by "
                f"to get one figure per {unit_field}",
                details={"field": field, "unit_field": unit_field, "use_instead": better},
            )
        notes.extend(mix_notes)

        split_notes, split_blockers = identity_split_notes(matched, args.group_by)
        if split_blockers and self._first_unit_block(args.dataset, f"group:{split_blockers[0][0]}"):
            label, id_field = split_blockers[0]
            raise ToolFailure(
                "invalid_argument",
                f"grouping by {label!r} splits the same entity across several groups, so the "
                "totals and the ranking would both be wrong",
                hint=f"group by {id_field!r} instead, which has one value per entity; "
                f"read {label!r} back afterwards if you need a name to show",
                details={"group_by": label, "use_instead": id_field},
            )
        notes.extend(split_notes)

        page = None
        if args.group_by:
            ordered = _sort_dicts(results, args.sort)
            end = args.offset + args.limit if args.limit else None
            window = ordered[args.offset : end]
            if len(window) < len(ordered):
                if args.offset:
                    notes.append(
                        f"{len(results)} group(s) in total; groups {args.offset + 1}-{args.offset + len(window)} are shown"
                    )
                else:
                    notes.append(f"{len(results)} group(s) in total; the top {len(window)} are shown")
            page = PageInfo(
                total=len(ordered),
                offset=args.offset,
                limit=args.limit or max(1, len(window)),
                next_offset=_next_offset(args.offset, len(window), len(ordered)),
            )
            if matched and len(args.group_by) == 1 and len(results) > max(50, len(matched) // 2):
                # One group per row means the grouping field is an id or a raw
                # timestamp; the answer the user wants is almost always coarser.
                # (With several fields - a security per client - many groups is the point.)
                notes.append(
                    f"grouping by {', '.join(field_label(name) for name in args.group_by)} gave "
                    f"{len(results)} group(s) for {len(matched)} row(s), which is close to one group "
                    "per record; group by a coarser field, or derive one with query_records `compute` "
                    "and `save_as`, for a summary"
                )
            data: Any = {"groups": window, "group_count": len(results)}
            if totals:
                # The whole the shares are of, over every group - not only the
                # ones shown - so the answer can state it without another call.
                data["totals"] = totals
        else:
            data = results[0] if results else {}

        return ToolResult(
            ok=True,
            tool="aggregate",
            data=data,
            stats=ToolStats(
                rows_total=len(rows),
                rows_matched=len(matched),
                values_used=used,
                values_missing=missing_values,
                values_invalid=invalid_values,
            ),
            issues=report.as_list() or None,
            page=page,
            notes=notes or None,
        )

    # -- T6: join_records --------------------------------------------------

    def tool_join_records(self, args: JoinRecordsArgs) -> ToolResult:
        """Combine records of two datasets or two sections by a key.

        This is how a cross-file question is answered without pushing
        hundreds of ids through the LLM to look them up one at a time.
        """
        left_dataset = self.store.get(args.left.dataset)
        right_dataset = self.store.get(args.right.dataset)
        path_notes: list[str] = []
        left_rows = collect_rows(left_dataset, args.left.path, path_notes)
        right_rows = collect_rows(right_dataset, args.right.path, path_notes)

        right_index: dict[str, list[Row]] = {}
        right_missing_key = 0
        for row in right_rows:
            key = _join_key(row.value(args.right.key))
            if key is None:
                right_missing_key += 1
                continue
            right_index.setdefault(key, []).append(row)

        joined: list[Row] = []
        unmatched_left: list[Any] = []
        left_missing_key = 0
        matched_keys: set[str] = set()

        for row in left_rows:
            key = _join_key(row.value(args.left.key))
            if key is None:
                left_missing_key += 1
                continue
            partners = right_index.get(key)
            if partners:
                matched_keys.add(key)
                for partner in partners:
                    joined.append(_merge_rows(row, partner, key))
            elif args.how == "left":
                joined.append(_merge_rows(row, None, key))
            else:
                unmatched_left.append(row.value(args.left.key))

        if not joined and args.how == "inner":
            raise ToolFailure(
                "join_no_matches",
                f"no key of {args.left.key!r} matched {args.right.key!r}",
                hint="check both key fields; keys are matched after trimming, lower-casing and \"123\" vs 123",
                details={
                    "left_examples": [row.value(args.left.key) for row in left_rows[:5]],
                    "right_examples": [row.value(args.right.key) for row in right_rows[:5]],
                },
            )

        report = FilterReport()
        where = resolve_relative_dates(parse_where(args.where), joined, self.today, path_notes)
        filtered = [row for row in joined if row_matches(row, where, report)]
        apply_compute(filtered, args.compute, report)
        ordered = sort_rows(filtered, args.sort)

        total = len(ordered)
        window = ordered[args.offset : args.offset + args.limit]
        out_rows = [self._project(row, args.select, args.depth) for row in window]

        notes: list[str] = list(path_notes)
        if args.save_as:
            notes.append(self._save_rows(args, ordered, window, total))
        unmatched_right = [
            rows_for[0].value(args.right.key)
            for key, rows_for in right_index.items()
            if key not in matched_keys
        ]
        if unmatched_left:
            shown = ", ".join(str(value) for value in unmatched_left[:5])
            notes.append(f"{len(unmatched_left)} left key(s) had no match, e.g. {shown}")
        if unmatched_right:
            shown = ", ".join(str(value) for value in unmatched_right[:5])
            notes.append(f"{len(unmatched_right)} right key(s) were unused, e.g. {shown}")
        if left_missing_key or right_missing_key:
            notes.append(
                f"rows without a key were skipped (left {left_missing_key}, right {right_missing_key})"
            )

        return ToolResult(
            ok=True,
            tool="join_records",
            data={"rows": out_rows},
            stats=ToolStats(rows_total=len(left_rows), rows_matched=total),
            issues=report.as_list() or None,
            page=PageInfo(
                total=total,
                offset=args.offset,
                limit=args.limit,
                next_offset=_next_offset(args.offset, len(window), total),
            ),
            notes=notes or None,
        )

    # -- T7: calculate -----------------------------------------------------

    def tool_calculate(self, args: CalculateArgs) -> ToolResult:
        """Exact arithmetic on numbers the LLM already has.

        The model is told never to do arithmetic itself, so every figure in
        an answer comes out of this tool or out of ``aggregate``.
        """
        expression = SafeExpression(args.expression)
        variables: dict[str, Decimal] = {}
        integral = True
        for name in expression.names:
            if name not in args.variables:
                raise ToolFailure(
                    "invalid_expression",
                    f"the expression uses {name!r}, but it is not in 'variables'",
                    hint="pass every name used in the expression, e.g. "
                    '{"expression": "a - b", "variables": {"a": 10, "b": 4}}',
                )
            converted = to_number(args.variables[name])
            if converted.status != "ok":
                raise ToolFailure("not_numeric", f"variable {name!r}: {converted.reason}")
            variables[name] = converted.value
            integral = integral and converted.integral

        value = expression.evaluate(variables)
        exact = value == value.to_integral_value()
        return ToolResult(
            ok=True,
            tool="calculate",
            data={
                "expression": args.expression,
                "variables": {name: number_out(number, True) for name, number in variables.items()},
                "result": number_out(value, prefer_int=integral and exact),
            },
        )


# ---------------------------------------------------------------------------
# 5. Small helpers used by the tools above
# ---------------------------------------------------------------------------


def _crosses_collection(root: SchemaNode, path: Sequence[Any]) -> bool:
    """Does this path go through a merged list or keyed collection?

    If it does, the schema shown describes every entry together, so the answer
    says so and the LLM does not read the counts as being about one record.
    """
    node = root
    for element in path:
        if node.keyed and "{*}" in node.children:
            return True
        if (isinstance(element, int) or element == "*") and "[*]" in node.children:
            return True
        next_node = schema_node_at(node, [element])
        if next_node is None:
            return False
        node = next_node
    return False


def _field_bounds(field: Any) -> tuple[float | None, float | None]:
    """The ``ge`` / ``le`` bounds declared on a model field, if any."""
    low = high = None
    for item in getattr(field, "metadata", ()) or ():
        if getattr(item, "ge", None) is not None:
            low = item.ge
        if getattr(item, "le", None) is not None:
            high = item.le
    return low, high


def repair_args(model: Any, raw: Any) -> tuple[Any, list[str]]:
    """Pull out-of-range numbers back into range instead of refusing the call.

    A model asking for ``limit: 999`` when the cap is 500 means "give me as
    many as you can", not "fail".  Rejecting the whole call cost a turn and
    taught the model nothing, so the number is clamped and the change is
    reported in ``notes`` - the LLM still learns the real cap, but it gets its
    data in the same turn (seen in the wild: aggregate with ``limit: 999``).
    """
    if not isinstance(raw, dict):
        return raw, []
    fixed = dict(raw)
    notes: list[str] = []

    # A wildcard written as an object - path: [{"*": null}] instead of ["*"] -
    # is a shape slip, not a different request.
    for key in ("path", "group_by"):
        value = fixed.get(key)
        if isinstance(value, list) and any(isinstance(item, dict) for item in value):
            cleaned = []
            for item in value:
                if isinstance(item, dict) and len(item) == 1:
                    only_key, only_value = next(iter(item.items()))
                    if only_value is None and isinstance(only_key, (str, int)):
                        cleaned.append(only_key)
                        continue
                cleaned.append(item)
            fixed[key] = cleaned
    for name, field in getattr(model, "model_fields", {}).items():
        key = name if name in fixed else (getattr(field, "alias", None) or name)
        if key not in fixed:
            continue
        value = fixed[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        low, high = _field_bounds(field)
        if high is not None and value > high:
            fixed[key] = int(high) if isinstance(value, int) else high
            notes.append(f"{key} {value} is above the maximum, so {high} was used")
        elif low is not None and value < low:
            fixed[key] = int(low) if isinstance(value, int) else low
            notes.append(f"{key} {value} is below the minimum, so {low} was used")
    return fixed, notes


def identity_split_notes(
    rows: Sequence[Row], group_by: Sequence[Any] | None
) -> tuple[list[str], list[tuple[str, str]]]:
    """Warn when grouping by a label splits what an id would keep together.

    Two counterparties can share a name, and one counterparty can be written
    two ways.  Grouping by the label then reports a fraction of the real total
    and the ranking comes out wrong, with nothing in the result to show it.
    If a field built from the same word ends in 'id' and has fewer distinct
    values, the label is splitting entities.
    """
    if not rows or not group_by:
        return [], []
    fields: list[str] = []
    for row in rows[:20]:
        if isinstance(row.record, dict):
            for key in row.record:
                if str(key) not in fields:
                    fields.append(str(key))

    def distinct(name: str) -> int:
        seen = set()
        for row in rows:
            value = row.value(name)
            if value is not MISSING and value is not None:
                seen.add(str(value))
        return len(seen)

    notes: list[str] = []
    blockers: list[tuple[str, str]] = []
    for name in group_by:
        label = field_label(name)
        words = set(_words_of(label))
        if not words or "id" in words:
            continue
        for candidate in fields:
            other = set(_words_of(candidate))
            if "id" not in other or not (other - {"id"}) & (words - {"name", "label", "title"}):
                continue
            label_count, id_count = distinct(label), distinct(candidate)
            if id_count and label_count > id_count:
                notes.append(
                    f"grouping by {label!r} gives {label_count} groups but {candidate!r} has only "
                    f"{id_count} distinct values, so the same entity is being split across groups; "
                    f"group by {candidate!r} to get one row per entity"
                )
                blockers.append((label, str(candidate)))
            break
    return notes, blockers


def _condition_values(where: Any) -> list[tuple[str, Any]]:
    """Every ``(field, wanted text)`` pair in a filter, for near-miss hints."""
    found: list[tuple[str, Any]] = []
    if isinstance(where, Condition):
        if where.op in ("==", "in", "contains", "starts_with", "ends_with"):
            for value in where.value if isinstance(where.value, (list, tuple)) else [where.value]:
                if isinstance(value, str) and value.strip():
                    found.append((field_label(where.field), value))
    elif isinstance(where, WhereGroup):
        for item in (where.all_ or []) + (where.any_ or []):
            found.extend(_condition_values(item))
    return found


def near_value_notes(rows: Sequence[Row], where: Any, max_fields: int = 2) -> list[str]:
    """'country = Deutschland matched nothing; the data has Germany, ...'

    A user rarely types the value exactly as the data stores it.  When a filter
    matches no row we look at what that field really contains and offer the
    closest values, so the next call can be right instead of the model guessing
    again or, worse, concluding the records do not exist.
    """
    notes: list[str] = []
    for field, wanted in _condition_values(where)[:max_fields]:
        seen: list[str] = []
        for row in rows:
            value = row.value(field)
            if isinstance(value, str) and value not in seen:
                seen.append(value)
            if len(seen) >= 500:
                break
        if not seen:
            continue
        close = [text for text, _ in _fuzzy(wanted, seen, 60)[:5]]
        if close:
            notes.append(f"no record has {field} = {wanted!r}; closest values present: " + ", ".join(repr(t) for t in close))
        else:
            notes.append(f"no record has {field} = {wanted!r}; examples present: " + ", ".join(repr(t) for t in seen[:5]))
    return notes


UNIT_FIELD_WORDS = ("currency", "ccy", "curr", "uom", "measure", "denomination")
NORMALISED_SUFFIXES = ("_base", "_std", "_standard", "_normalised", "_normalized", "_common")
# Words that mean the field carries no unit, so mixing currencies cannot make
# it wrong.  Matched whole-word, never as a substring: "paid_amount" contains
# "id_" and is very much an amount.
UNIT_FREE_WORDS = frozenset(
    {
        "date", "time", "year", "month", "day", "id", "code", "ref", "reference",
        "count", "qty", "quantity", "rate", "ratio", "percent", "pct", "margin",
        "number", "num", "index", "status", "name", "type", "method",
    }
)


def _words_of(name: str) -> list[str]:
    """Split a field name into its words: 'total_inr' and 'totalInr' -> ['total', 'inr']."""
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(name))
    return [part for part in re.split(r"[^a-z0-9]+", text.casefold()) if part]


def _is_unit_free(name: str) -> bool:
    """A date, an id, a count or a ratio is not money and never mixes units."""
    return any(word in UNIT_FREE_WORDS for word in _words_of(name))


def _stem(name: str, marks: Sequence[str]) -> set[str]:
    """The name's words, with the unit and filler words taken out.

    ``total_amount`` and ``total_inr`` both reduce to ``{"total"}``, which is
    what makes them the same measure on two bases.
    """
    drop = set(marks) | {"amount", "amt", "value", "val"}
    return {word for word in _words_of(name) if word not in drop}


def _converted_twin(field: str, fields: Sequence[str], marks: Sequence[str]) -> str | None:
    """The same measure already on one basis: total_amount -> total_inr.

    Only a field built from the same words counts.  Offering ``total_inr`` as a
    replacement for ``profit`` is not a fix the model can act on, and telling it
    to do that was what made it loop.
    """
    wanted_stem = _stem(field, marks)
    if not wanted_stem:
        return None
    for candidate in fields:
        low = str(candidate).casefold()
        if low == str(field).casefold():
            continue
        carries_unit = any(mark in low for mark in marks) or low.endswith(NORMALISED_SUFFIXES)
        if not carries_unit:
            continue
        if any(word in str(candidate).casefold() for word in ("fx", "rate", "conversion", "exchange")):
            continue
        # The same words exactly, not merely an overlapping one: 'total_cost'
        # and 'total_inr' share "total" and are different measures.
        if _stem(candidate, marks) == wanted_stem:
            return str(candidate)
    return None


def _looks_like_unit_field(name: str) -> bool:
    """Is this field the one that says which currency / unit a row is in?

    Whole words only: 'base_currency' is one, 'current_price' is not (it
    holds prices, and treating it as a unit flagged every holdings total).
    """
    return any(word in UNIT_FIELD_WORDS for word in _words_of(name))


def unit_mix_notes(
    rows: Sequence[Row],
    metrics: Sequence[Any],
    sort: Any = None,
    group_by: Sequence[Any] | None = None,
) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Catch a raw amount totalled or ranked across different units.

    The most expensive mistake this agent makes is confident and invisible:
    summing or ranking a per-record amount over rows that are in four
    different currencies.  The arithmetic is right and the number is
    meaningless.  The model cannot be relied on to check the currency column
    every time - told in a note, it explained the note away and kept the number
    - so the data layer checks instead.

    Returns ``(notes, blockers)``.  A blocker is ``(field, unit field, the
    field to use)`` and only appears when the data really does offer a column
    already on one basis; the caller turns those into an error so the call is
    redone.  With no such column there is nothing better to suggest, so it
    stays a note and the work goes on.  Grouping by the unit field is a valid
    way to ask the question and never blocks.
    """
    if not rows:
        return [], []
    fields: list[str] = []
    for row in rows[:20]:
        if isinstance(row.record, dict):
            for key in row.record:
                if str(key) not in fields:
                    fields.append(str(key))
    unit_fields = [name for name in fields if _looks_like_unit_field(name)]
    if not unit_fields:
        return [], []
    grouped = {str(name).casefold() for name in (group_by or ())}

    wanted: list[str] = []
    for metric in metrics or ():
        op = getattr(metric, "op", None)
        field = getattr(metric, "field", None)
        if op in ("sum", "avg", "min", "max", "median") and isinstance(field, str):
            wanted.append(field)
    for item in sort or ():
        field = getattr(item, "field", None)
        if isinstance(field, str):
            wanted.append(field)
    if not wanted:
        return [], []

    notes: list[str] = []
    blockers: list[tuple[str, str, str]] = []
    for unit_field in unit_fields[:1]:
        if unit_field.casefold() in grouped:
            # Per-unit figures are exactly what group_by asks for, and they are
            # meaningful, so nothing here is wrong.
            continue
        seen: list[str] = []
        for row in rows:
            value = row.value(unit_field)
            if value is not MISSING and value is not None:
                text = str(value)
                if text not in seen:
                    seen.append(text)
            if len(seen) > 8:
                break
        if len(seen) < 2:
            continue
        marks = [text.casefold() for text in seen]
        for field in dict.fromkeys(wanted):
            low = field.casefold()
            if any(mark in low for mark in marks) or low.endswith(NORMALISED_SUFFIXES):
                continue  # this one is already on a single basis
            if _is_unit_free(field):
                continue  # a date, an id, a count or a ratio carries no unit
            note = (
                f"these rows span {len(seen)} values of {unit_field!r} ({', '.join(seen[:6])}), "
                f"so totalling, ranking or comparing {field!r} across them mixes units and the "
                "result is not meaningful"
            )
            twin = _converted_twin(field, fields, marks)
            if twin:
                note += f"; {twin!r} is the same measure already on one basis"
                blockers.append((field, unit_field, twin))
            else:
                note += (
                    "; there is no converted column for it, so convert with the rate field, "
                    f"group by {unit_field!r}, or say in the answer that the figure mixes units"
                )
            notes.append(note)
    return notes, blockers


def _short_validation_error(exc: Exception) -> str:
    """Turn a pydantic error into one short line the LLM can act on."""
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return str(exc)
    parts = []
    for error in errors()[:4]:
        location = ".".join(str(item) for item in error.get("loc", ())) or "(root)"
        parts.append(f"{location}: {error.get('msg')}")
    return "; ".join(parts)


def _next_offset(offset: int, returned: int, total: int) -> int | None:
    """Where the next page starts, or ``None`` when this was the last one.

    Nothing returned means nothing moved, so there is no next page to point
    at: resuming from the same offset would ask the same question forever.
    """
    if returned <= 0:
        return None
    position = offset + returned
    return position if position < total else None


def _record_pattern(path: Sequence[Any]) -> tuple | None:
    """The records a wildcard path reads a field of: the path up to its last ``*``."""
    stars = [position for position, element in enumerate(path) if element == "*"]
    if not stars or stars[-1] == len(path) - 1:
        return None
    return tuple(path[: stars[-1] + 1])


def _fit_items(items: list[Any], budget: int) -> list[Any]:
    """Drop items from the end until the list fits into ``budget`` tokens."""
    while items and estimate_tokens(items) > budget:
        items.pop()
    return items


def _fit_window(window: list, shape_one: Any, depth: int, budget: int) -> tuple[list, str | None]:
    """Fit one page of items into ``budget``, losing detail before losing items.

    The items are shaped at ``depth``; when not even one of them fits, the
    depth is lowered and they are shaped again.  Fewer fields on every item is
    far more use to the model than an empty list, which tells it nothing and
    reads like "there is no data here".

    Returns the items and a note saying what had to give, so a short page is
    never silent.
    """
    asked = depth
    items: list[Any] = []
    kept: list[Any] = []
    while True:
        items = [shape_one(item, depth) for item in window]
        kept = _fit_items(list(items), budget)
        if kept or depth <= 0 or not items:
            break
        depth -= 1
    if items and not kept:
        # One item over budget still shows the shape of the data; nothing does not.
        kept = items[:1]
    notes = []
    if depth < asked:
        notes.append(f"shaped at depth {depth} instead of {asked} to fit the result budget")
    if len(kept) < len(items):
        notes.append(f"{len(kept)} of {len(items)} items fit; ask for the rest with offset")
    return kept, "; ".join(notes) or None


_ID_LIKE_RE = re.compile(r"[+-]?0\d+")


def _group_identity(value: Any) -> Any:
    """What makes two values "the same" for group_by, distinct and value_counts.

    The same rule a filter and a join already use: case, outer and repeated
    spaces, and the way a plain number is written ("1,000" and 1000) do not
    split a group.  Ids keep their leading zeros, and objects and lists are
    compared whole.  ``None`` means "no value".
    """
    if value is MISSING or value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (dict, list)):
        return ("json", compact_json(value))
    if isinstance(value, (int, float, Decimal)):
        converted = to_number(value)
        return ("number", converted.value) if converted.status == "ok" else ("text", normalise_text(value))
    if isinstance(value, str):
        text = value.strip()
        if not _ID_LIKE_RE.fullmatch(text) and not (text.isdigit() and len(text) > 15):
            converted = to_number(text)
            if converted.status == "ok" and converted.note in (None, "thousand separators removed"):
                return ("number", converted.value)
        return ("text", normalise_text(value))
    return ("text", normalise_text(value))


def _group_display(value: Any) -> Any:
    """How a group key is shown: the value itself, objects and lists as short text."""
    if value is MISSING or (isinstance(value, float) and math.isnan(value)):
        return None
    if isinstance(value, (dict, list)):
        return compact_json(value)[:60]
    return value


def _metric_alias(metric: Metric) -> str:
    """Default name of a metric in the result, e.g. ``sum_units``.

    A metric with its own ``where`` gets ``_where`` on the end, so a filtered
    count never overwrites the plain ``count`` of the group beside it.
    """
    target = metric.field or metric.expr or "rows"
    clean = re.sub(r"[^0-9a-zA-Z_]+", "_", str(target)).strip("_")
    alias = f"{metric.op}_{clean}" if metric.op != "count" else "count"
    return f"{alias}_where" if metric.where else alias


_NUMERIC_OPS = ("sum", "avg", "min", "max", "median")
_SHARE_OPS = ("count", "sum")  # the metrics whose group values add up to a whole
_HUNDRED = Decimal(100)
_SHARE_PLACES = Decimal("0.01")


def _share(part: Any, whole: Decimal) -> float | int | None:
    """``part`` as a percentage of ``whole``, to two decimals, half up."""
    number = to_number(part)
    if number.status != "ok" or whole == 0:
        return None
    return number_out((number.value / whole * _HUNDRED).quantize(_SHARE_PLACES, rounding=ROUND_HALF_UP))


def _add_shares(results: list[dict], args: AggregateArgs, notes: list[str]) -> dict[str, Any]:
    """``percent_of_total``: each group's share of the whole, as ``<alias>_pct``.

    The whole is taken over every group, before sort, limit and offset, so the
    shares of a top-N are shares of the real total - which the model could not
    work out from the groups it is shown.  Returns that total per alias.
    For ``value_counts`` each value gets its share of the values counted.
    """
    totals: dict[str, Any] = {}
    for metric in args.metrics:
        if not metric.percent_of_total:
            continue
        alias = metric.alias or _metric_alias(metric)
        if metric.op == "value_counts":
            for entry in results:
                items = entry.get(alias)
                if not isinstance(items, list):
                    continue
                whole = sum((Decimal(item["count"]) for item in items if isinstance(item, dict)), Decimal(0))
                for item in items:
                    if isinstance(item, dict):
                        item["pct"] = _share(item["count"], whole)
            continue
        if metric.op not in _SHARE_OPS:
            notes.append(
                f"percent_of_total works with count, sum and value_counts, so it was not applied to {alias!r} ({metric.op})"
            )
            continue
        if not args.group_by:
            notes.append(
                f"percent_of_total on {alias!r} needs group_by: a single result is 100% of itself. For the share "
                "of a subset, add a second metric with its own 'where' and divide the two in 'compute'"
            )
            continue
        numbers = [to_number(entry.get(alias)) for entry in results]
        values = [number.value for number in numbers if number.status == "ok"]
        whole = sum(values, Decimal(0))
        if whole == 0:
            notes.append(f"the total of {alias!r} over all groups is 0, so no share could be worked out")
            for entry in results:
                entry[f"{alias}_pct"] = None
            continue
        if any(value < 0 for value in values) and any(value > 0 for value in values):
            notes.append(
                f"{alias!r} is positive in some groups and negative in others, so a share can be below 0% or "
                "above 100%; say so, or report the positive and the negative groups separately"
            )
        for entry in results:
            entry[f"{alias}_pct"] = _share(entry.get(alias), whole)
        integral = all(number.integral for number in numbers if number.status == "ok")
        totals[alias] = number_out(whole, prefer_int=integral)
    return totals


def _compute_over_metrics(results: list[dict], args: AggregateArgs, report: FilterReport) -> None:
    """``compute`` of aggregate: arithmetic over the metric values of each group.

    This is what makes a ratio of two totals per group - a return on cost, a
    margin, the share of a subset - one call instead of one ``calculate`` per
    group.  A group where it cannot run (a division by zero, a metric with no
    value) gets ``None`` and is reported in ``issues``; it never fails the call.
    An expression naming something that is not in the result fails at once,
    with the names that are.
    """
    if not args.compute:
        return
    group_fields = [field_label(name) for name in args.group_by or []]
    taken = {metric.alias or _metric_alias(metric) for metric in args.metrics} | set(group_fields)
    known: set[str] = set()
    for entry in results:
        known.update(str(key) for key in entry)
    for alias, source in args.compute.items():
        if alias in taken:
            raise ToolFailure(
                "invalid_argument",
                f"compute alias {alias!r} is already the name of a metric or a group field",
                hint="give the computed value a name of its own",
            )
        expression = SafeExpression(source)
        unknown = [name for name in expression.names if name not in known]
        if unknown and results:
            raise ToolFailure(
                "invalid_expression",
                f"compute {alias!r} uses {', '.join(repr(name) for name in unknown)}, which is not in the result of this call",
                hint="compute works on the metric aliases of the same call; names here: " + ", ".join(sorted(known)),
            )
        for entry in results:
            variables = {name: entry.get(name) for name in expression.names}
            try:
                value = expression.evaluate(variables)
            except ToolFailure as failure:
                entry[alias] = None
                report.add(
                    failure.code,
                    alias,
                    {"group": {name: entry.get(name) for name in group_fields}, "reason": failure.message},
                )
                continue
            entry[alias] = number_out(value, prefer_int=value == value.to_integral_value())
        known.add(alias)  # a later compute entry may use this one


def _metric_values(metric: Metric, rows: list[Row], report: FilterReport) -> list[tuple[Row, Any]]:
    """The raw value each row contributes to a metric (field or expression)."""
    if metric.expr:
        expression = SafeExpression(metric.expr)
        out = []
        for row in rows:
            variables = {name: (None if row.value(name) is MISSING else row.value(name)) for name in expression.names}
            try:
                out.append((row, number_out(expression.evaluate(variables))))
            except ToolFailure as failure:
                report.add(failure.code, metric.expr, {"path": row.meta.get("_path"), "reason": failure.message})
                out.append((row, MISSING))
        return out
    if not metric.field:
        return [(row, None) for row in rows]
    return [(row, row.value(metric.field)) for row in rows]


def _run_metric(metric: Metric, rows: list[Row], report: FilterReport) -> tuple[Any, tuple[int, int, int]]:
    """Work out one metric over one group.

    Returns the value and the counts ``(used, missing, invalid)`` so the tool
    can report exactly how many values went into the number.
    """
    label = metric.field or metric.expr or "rows"
    if metric.op == "count":
        return len(rows), (len(rows), 0, 0)

    pairs = _metric_values(metric, rows, report)
    raw = [value for _, value in pairs]

    if metric.op in ("distinct", "count_distinct", "value_counts"):
        present = [value for value in raw if value is not MISSING and _group_identity(value) is not None]
        missing = len(raw) - len(present)
        counts: Counter = Counter()
        first_seen: dict[Any, Any] = {}
        for value in present:
            identity = _group_identity(value)
            counts[identity] += 1
            first_seen.setdefault(identity, _group_display(value))
        if metric.op == "count_distinct":
            return len(counts), (len(present), missing, 0)
        if metric.op == "value_counts":
            top = [{"value": first_seen[identity], "count": count} for identity, count in counts.most_common(20)]
            if len(counts) > 20:
                # Say what was left out, with its count, so the counts shown
                # still add up to every value and nothing reads as complete.
                rest = sum(count for _, count in counts.most_common()[20:])
                top.append({"value": f"... +{len(counts) - 20} more values", "count": rest})
            return top, (len(present), missing, 0)
        distinct = list(first_seen.values())
        return (distinct[:50], (len(present), missing, 0)) if len(distinct) <= 50 else (
            distinct[:50] + [f"... +{len(distinct) - 50} more"],
            (len(present), missing, 0),
        )

    numbers: list[Decimal] = []
    integral = True
    missing = invalid = 0
    currencies: set[str] = set()
    for row, value in pairs:
        if value is MISSING:
            missing += 1
            continue
        converted = to_number(value)
        if converted.status == "ok":
            numbers.append(converted.value)
            integral = integral and converted.integral
            if converted.currency:
                currencies.add(converted.currency)
        elif converted.status == "missing":
            missing += 1
            report.add("field_missing", field_label(label), {"path": row.meta.get("_path"), "value": _example_snippet(value), "reason": converted.reason})
        else:
            invalid += 1
            report.add("not_numeric", field_label(label), {"path": row.meta.get("_path"), "value": _example_snippet(value), "reason": converted.reason})
    if currencies:
        report.currencies.setdefault(field_label(label), set()).update(currencies)

    if not numbers:
        # min / max also work on text and dates, not only on numbers.
        if metric.op in ("min", "max"):
            texts = [value for _, value in pairs if isinstance(value, str)]
            if texts:
                chosen = min(texts, key=normalise_text) if metric.op == "min" else max(texts, key=normalise_text)
                return chosen, (len(texts), missing, invalid)
        return None, (0, missing, invalid)

    if metric.op == "sum":
        return number_out(sum(numbers, Decimal(0)), integral), (len(numbers), missing, invalid)
    if metric.op == "avg":
        return number_out(sum(numbers, Decimal(0)) / Decimal(len(numbers))), (len(numbers), missing, invalid)
    if metric.op == "min":
        return number_out(min(numbers), integral), (len(numbers), missing, invalid)
    if metric.op == "max":
        return number_out(max(numbers), integral), (len(numbers), missing, invalid)
    if metric.op == "median":
        ordered = sorted(numbers)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return number_out(ordered[middle], integral), (len(numbers), missing, invalid)
        average = (ordered[middle - 1] + ordered[middle]) / Decimal(2)
        return number_out(average), (len(numbers), missing, invalid)
    raise ToolFailure("invalid_argument", f"unknown op {metric.op!r}")  # pragma: no cover


def _row_fields(row: Row, limit: int = 30) -> list[str]:
    """The field names a record offers, including ``_key`` and ``_parent_key``."""
    names = [str(key) for key in row.meta if key != "_path"]
    if isinstance(row.record, dict):
        names += [str(key) for key in row.record]
    names += list(row.computed)
    return names[:limit]


def _value_examples(rows: list[Row], field: Any, limit: int = 3) -> list[str]:
    """A few real values of a field, used in the "cannot sum" error.

    When no value of a field can be read as a number the tool fails with
    these examples rather than returning 0, because a wrong 0 looks like a
    real answer and an error does not.
    """
    examples = []
    for row in rows:
        value = row.value(field)
        if value is MISSING or value is None:
            continue
        examples.append(repr(_example_snippet(value)))
        if len(examples) >= limit:
            break
    return examples


def _sort_dicts(rows: list[dict], sort: Sequence[SortSpec] | None) -> list[dict]:
    """Sort plain dicts (used for aggregate groups) with the same rules as rows."""
    if not sort:
        return rows
    ordered = list(rows)
    for spec in reversed(list(sort)):
        reverse = spec.order == "desc"
        ordered.sort(key=lambda row: _sort_key(row.get(spec.field, MISSING), reverse), reverse=reverse)
    return ordered


def _join_key(value: Any) -> str | None:
    """Canonical form of a join key: trimmed, lower-cased, ``"123"`` == ``123``."""
    if value is MISSING or value is None:
        return None
    number = to_number(value)
    if number.status == "ok" and number.integral:
        return str(int(number.value))
    if isinstance(value, (dict, list)):
        return None
    return normalise_text(value)


def _merge_rows(left: Row, right: Row | None, key: str) -> Row:
    """Put a left and a right record into one row; clashing names get ``right_``."""
    merged: dict[str, Any] = {}
    if isinstance(left.record, dict):
        merged.update({str(name): value for name, value in left.record.items()})
    merged.update(left.computed)
    for name, value in left.meta.items():
        if not name.startswith("_"):
            merged.setdefault(name, value)  # the ids of the records the left row sits in
    if right is not None and isinstance(right.record, dict):
        for name, value in right.record.items():
            name = str(name)
            merged[name if name not in merged else f"right_{name}"] = value
        for name, value in right.meta.items():
            if name == "_key" and "_key" not in merged:
                merged["_right_key"] = value
    meta = {"_path": left.meta.get("_path"), "_key": key}
    if right is None:
        merged["_matched"] = False
    return Row(merged, meta, {})
