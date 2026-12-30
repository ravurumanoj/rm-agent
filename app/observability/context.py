"""Per-query identity (correlation id, session, user) carried through async code.

Bind it once at the entry point; every span, log line and metric attribute created inside inherits it:

    with query_context(correlation_id=request_id, session_id=chat_id, user_id=user):
        ...  # spans get app.correlation_id / session.id / user.id, logs get correlation_id

Child tasks (asyncio, LangGraph branches) inherit it automatically through contextvars.

The end of this module holds the SQL queries for the Arize AX custom metrics (dashboards).
"""

from __future__ import annotations

import uuid
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace

NO_CORRELATION_ID = "-"


@dataclass(frozen=True)
class QueryContext:
    correlation_id: str = NO_CORRELATION_ID
    session_id: str = ""
    user_id: str = ""
    user_name: str = ""
    user_email: str = ""


_current: ContextVar[QueryContext] = ContextVar("observability_query_context", default=QueryContext())


def new_correlation_id() -> str:
    return uuid.uuid4().hex


def current_query_context() -> QueryContext:
    return _current.get()


def get_correlation_id() -> str:
    return _current.get().correlation_id


def bind_query_context(
    *,
    correlation_id: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    user_name: str | None = None,
    user_email: str | None = None,
) -> Token:
    """Set identity fields (unset ones keep their current value); returns a token for reset_query_context."""
    current = _current.get()
    updated = replace(
        current,
        correlation_id=(correlation_id or "").strip() or current.correlation_id,
        session_id=(session_id or "").strip() or current.session_id,
        user_id=(user_id or "").strip() or current.user_id,
        user_name=(user_name or "").strip() or current.user_name,
        user_email=(user_email or "").strip() or current.user_email,
    )
    return _current.set(updated)


def reset_query_context(token: Token) -> None:
    _current.reset(token)


@contextmanager
def query_context(
    *,
    correlation_id: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    user_name: str | None = None,
    user_email: str | None = None,
) -> Generator[QueryContext]:
    """Bind identity for the block; a missing correlation id is generated so every query has one."""
    if not correlation_id and get_correlation_id() == NO_CORRELATION_ID:
        correlation_id = new_correlation_id()
    token = bind_query_context(
        correlation_id=correlation_id,
        session_id=session_id,
        user_id=user_id,
        user_name=user_name,
        user_email=user_email,
    )
    try:
        yield _current.get()
    finally:
        reset_query_context(token)


# ==================================================================================================================
# Arize AX custom metrics (SQL)
# ==================================================================================================================
# These queries are pasted into the Arize custom metric editor by hand; the app code does not use them.
# They follow Arize AQL: one SELECT over FROM model (the span table), no GROUP BY or subqueries; a column with dots
# is wrapped in double quotes ("attributes.app.query.outcome"); FILTER (WHERE ...) scopes one aggregate; there is no
# IN or COALESCE (use OR and CASE WHEN ... IS NULL instead), and no CAST.
# Numbers: SUM and AVG need a numeric column. Custom app.* attributes come back as strings, so aggregate the
# OpenInference keys instead (llm.token_count.*, latency_ms); = and FILTER (WHERE ...) on app.* work either way.
# Columns used: name (span name), "status_code" ('OK' or 'ERROR'), latency_ms (span duration, per span),
# "attributes.<key>".
# If your Arize version names a column differently, change it in the editor.
# Rates return a value between 0 and 1; multiply by 100 for a percentage.
# Per-query metrics read the root span, which is always named 'query' (the same rows as parent_id IS NULL).
# Per graph node (dashboards, filters): use "attributes.graph.node.name", the plain node name. graph.node.id is
# name#2, name#3 for repeats (parallel calls of one tool, a re-run on a replan), so it splits one node into several.
# A completed turn has attributes.app.query.outcome; a turn that crashed has no query attributes.
# To chart one: save the query as a custom metric, then pick that metric in a dashboard widget.


# ------------------------------------------------------------------------------------------------------------------
# Title        : 1a. Error rate per component
# Description  : Share of one component's spans that ended with an error.
# How it works : Spans with status ERROR divided by all spans with the chosen span name.
# Usage        : Replace 'agent.portfolio' with the component to measure.
# Graph nodes  : node.orchestrator, node.reduce_outputs, node.sufficiency_check, node.final_agent.
# Agents       : agent.portfolio, agent.client_interaction, agent.admin.
# Span kinds   : For a whole kind use WHERE "attributes.openinference.span.kind" = 'LLM' (or 'TOOL', 'AGENT').
# Notes        : Handled fallbacks (e.g. the safe default or the fallback answer) count as errors; see 1b.
# Widget       : Time series, one line per component (save one metric per component).
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_ERROR_RATE_PER_COMPONENT = """
SELECT COUNT(*) FILTER (WHERE "status_code" = 'ERROR') * 1.0 / COUNT(*)
FROM model
WHERE name = 'agent.portfolio'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 1b. Hard error rate per component
# Description  : Same as 1a, but handled fallbacks are not counted as errors.
# How it works : Errors whose attributes.app.error.kind is 'fallback' are left out of the failed count.
# Widget       : Time series, one line per component, next to 1a.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_ERROR_RATE_PER_COMPONENT_HARD_FAILURES = """
SELECT COUNT(*) FILTER (WHERE "status_code" = 'ERROR'
                         AND ("attributes.app.error.kind" IS NULL OR "attributes.app.error.kind" <> 'fallback'))
       * 1.0 / COUNT(*)
FROM model
WHERE name = 'agent.portfolio'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 2a. Tool failure rate per call
# Description  : Share of tool calls that still failed after their retries.
# How it works : TOOL spans with status ERROR divided by all TOOL spans (MCP tools and the admin CLM call).
# Notes        : A call that worked but found no data counts as a success.
# Notes        : For one tool add: AND "attributes.tool.name" = '<tool name>'.
# Notes        : For every tool at once, leave the query as it is and let the widget group by
#                "attributes.tool.name"; 2c and 2d give the call and failure counts behind the rate.
# Widget       : Time series; put 2a and 2b on one chart to compare.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_TOOL_FAILURE_RATE_PER_CALL = """
SELECT COUNT(*) FILTER (WHERE "status_code" = 'ERROR') * 1.0 / COUNT(*)
FROM model
WHERE "attributes.openinference.span.kind" = 'TOOL'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 2b. Tool failure rate per query
# Description  : Failed tool calls as a share of all tool calls, from the per-query counts.
# How it works : Sum of app.query.tool_failure_count divided by sum of app.query.tool_call_count on root spans.
# Notes        : When an agent is re-run on a replan, only its last run is counted.
# Widget       : Time series; put 2a and 2b on one chart to compare.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_TOOL_FAILURE_RATE_PER_QUERY = """
SELECT SUM("attributes.app.query.tool_failure_count") * 1.0 / SUM("attributes.app.query.tool_call_count")
FROM model
WHERE name = 'query' AND "attributes.app.query.tool_call_count" > 0
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 2c. Tool calls
# Description  : How many tool calls were made; grouped by tool name it is the per-tool call volume.
# How it works : Counts TOOL spans, one per call (retries of one call stay inside that call's span).
# Usage        : AQL has no GROUP BY, so the split by tool is done by the widget: group by "attributes.tool.name".
#                One tool name per row appears on its own, including tools added later.
# Widget       : Pivot table, one row per tool, and it needs no saved metric: row dimension "attributes.tool.name",
#                widget filter "attributes.openinference.span.kind" = 'TOOL', value dimension latency_ms with the
#                metric Count - that counts the spans, as every span has a latency. The value picker lists numeric
#                dimensions only, so the tool name goes in the row, never in the value; an "(empty)" row means the
#                span kind filter is missing. 2d is this same table with one filter more. A failure rate column
#                (2a) belongs in THIS table, not in 2d's: a widget filter is ANDed with the metric's own WHERE, so
#                next to 2d's 'ERROR' filter 2a would have only failures in its denominator and always read 100 %.
#                See the dashboard recipe at the end of this module.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_TOOL_CALLS = """
SELECT COUNT(*)
FROM model
WHERE "attributes.openinference.span.kind" = 'TOOL'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 2d. Failed tool calls
# Description  : How many tool calls still failed after their retries; grouped by tool name, the failures per tool.
# How it works : Counts TOOL spans with status ERROR, the numerator of 2a.
# Notes        : A call that worked but found no data counts as a success, so it is not in here.
# Widget       : A second pivot table beside 2c's, set up the same way, plus the widget filter "status_code" =
#                'ERROR'. A tool with no failures has no row at all, so read the full tool list from 2c's table.
#                Also useful as a single value tile (Statistic widget) for the window total; that widget shows one
#                number and has no group by, so a per-tool tile needs one saved copy of the query per tool.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_TOOL_CALLS_FAILED = """
SELECT COUNT(*) FILTER (WHERE "status_code" = 'ERROR')
FROM model
WHERE "attributes.openinference.span.kind" = 'TOOL'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 3a. Sufficiency loop rate per query
# Description  : Share of data requests that the sufficiency check sent back for a replan at least once.
# How it works : Root spans with app.decision.replan_count > 0 divided by all data-request root spans.
# Notes        : A loop that ends with a question to the RM is not counted here; 3b counts it.
# Widget       : Time series.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_SUFFICIENCY_LOOP_RATE_PER_QUERY = """
SELECT COUNT(*) FILTER (WHERE "attributes.app.decision.replan_count" > 0) * 1.0 / COUNT(*)
FROM model
WHERE name = 'query' AND "attributes.app.decision.intent" = 'data_request'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 3b. Sufficiency loop rate per check
# Description  : Share of sufficiency checks that sent the turn back to the orchestrator.
# How it works : Checks with verdict 'replan' or 'ask_human' divided by all node.sufficiency_check spans.
# Notes        : Other verdicts are 'sufficient', 'partial' and 'unverified' (the check itself failed).
# Widget       : Time series.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_SUFFICIENCY_LOOP_RATE_PER_CHECK = """
SELECT COUNT(*) FILTER (WHERE "attributes.app.decision.sufficiency_verdict" = 'replan'
                         OR "attributes.app.decision.sufficiency_verdict" = 'ask_human')
       * 1.0 / COUNT(*)
FROM model
WHERE name = 'node.sufficiency_check'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 4a. Map-reduce invocation rate
# Description  : Share of completed turns where map-reduce condensed large data with the LLM.
# How it works : Root spans with app.query.map_reduce_count > 0 divided by all completed root spans.
# Widget       : Time series.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_MAP_REDUCE_INVOCATION_RATE = """
SELECT COUNT(*) FILTER (WHERE "attributes.app.query.map_reduce_count" > 0) * 1.0 / COUNT(*)
FROM model
WHERE name = 'query' AND "attributes.app.query.outcome" IS NOT NULL
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 4b. Map-reduce token consumption
# Description  : Total tokens used by the internal LLM calls of map-reduce.
# How it works : Sums the token counts of those calls' own LLM spans, picked out by their call name: app.llm_call is
#                the dotted path of the call, e.g. portfolio_agent.react.step_2.map_reduce.map.part_1.
# Notes        : It reads the LLM spans, not the step span's app.map_reduce.token_count.total, because SUM needs a
#                numeric column and custom app.* attributes come back as strings (see the AQL notes above). The
#                number is the same: a step's totals are exactly these calls. Prompt + completion, because Arize AX
#                treats llm.token_count.total as optional. Their cost is in Arize AX's own cost columns too.
# Widget       : Time series, or a single value tile for the total.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_MAP_REDUCE_TOKENS = """
SELECT SUM("attributes.llm.token_count.prompt") + SUM("attributes.llm.token_count.completion")
FROM model
WHERE "attributes.app.llm_call" LIKE '%map_reduce%'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 5. Citation coverage %
# Description  : Average share of answer statements that cite a source, for data requests only.
# How it works : Average of app.quality.citation_coverage over data-request turns that ended with an answer.
# Notes        : Statements are sentences, list items and table data rows: the units the answer prompt cites.
#                Headings, bold label lines, lead-ins ending in ':', table header rows and calculated values are
#                not counted. Markers: [sourceN], [N] and <sup>N</sup>, also when placed after the full stop.
#                Plain-language explanations still count, so a well-cited answer can read a little under 100 %.
# Notes        : The CASE counts a turn with nothing to measure (no coverage value) as 0 %; an answer that cites
#                nothing already has coverage 0. Turns recorded before this rule were scored without table rows.
# Widget       : Single value tile and/or time series.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_CITATION_COVERAGE_PCT = """
SELECT AVG(CASE WHEN "attributes.app.quality.citation_coverage" IS NULL THEN 0
                ELSE "attributes.app.quality.citation_coverage" END) * 100
FROM model
WHERE name = 'query'
  AND "attributes.app.decision.intent" = 'data_request'
  AND "attributes.app.query.outcome" = 'answer'
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 6. Out-of-scope rate
# Description  : Share of completed turns declined as outside what the assistant supports.
# How it works : Root spans with intent 'out_of_scope' divided by all completed root spans.
# Widget       : Time series; put 6 and 7 on one chart as two lines.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_OUT_OF_SCOPE_RATE = """
SELECT COUNT(*) FILTER (WHERE "attributes.app.decision.intent" = 'out_of_scope') * 1.0 / COUNT(*)
FROM model
WHERE name = 'query' AND "attributes.app.query.outcome" IS NOT NULL
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 7. Unsafe request rate
# Description  : Share of completed turns declined as unsafe.
# How it works : Root spans with intent 'unsafe' divided by all completed root spans.
# Widget       : Time series; put 6 and 7 on one chart as two lines.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_UNSAFE_RATE = """
SELECT COUNT(*) FILTER (WHERE "attributes.app.decision.intent" = 'unsafe') * 1.0 / COUNT(*)
FROM model
WHERE name = 'query' AND "attributes.app.query.outcome" IS NOT NULL
"""

# ------------------------------------------------------------------------------------------------------------------
# Title        : 8. P95 latency (ms)
# Description  : Time within which 95 % of turns finish; 1 turn in 20 takes longer.
# How it works : 95th percentile of the root span duration, which covers the whole turn.
# Notes        : latency_ms is each span's own wall-clock time, so parallel work is never added up. Arize AX span
#                metrics count every span: keep the WHERE clause, or the percentile mixes turns with tool calls.
# Notes        : For one component, change the WHERE clause as in 1a; for one tool use
#                WHERE "attributes.openinference.span.kind" = 'TOOL' AND "attributes.tool.name" = '<tool name>'.
# Widget       : Time series, next to p50/p99 if you have them.
# ------------------------------------------------------------------------------------------------------------------
ARIZE_METRIC_P95_LATENCY_MS = """
SELECT APPROX_QUANTILE(latency_ms, quantile=0.95)
FROM model
WHERE name = 'query'
"""


# ------------------------------------------------------------------------------------------------------------------
# Dashboard recipe: error rate for every tool, without one metric per tool
# ------------------------------------------------------------------------------------------------------------------
# A custom metric always returns a single number (AQL has no GROUP BY), so the per-tool split comes from the widget,
# which repeats the metric once per value of the dimension it groups by. Group by "attributes.tool.name": the tool
# name as the model called it. A tool added later shows up on its own, with no change to the metric.
#
# 1. Save 2c, 2d and 2a as custom metrics (project > Custom Metrics > new metric, paste the query, save).
# 2. Dashboard > add widget > pivot table (the widget type that takes a "Group By" dimension).
# 3. Group by dimension: "attributes.tool.name". Add the three metrics as the columns: 2c (calls), 2d (failed),
#    2a (failure rate, 0-1; multiply the query by 100 in a copy of it if the table should read as a percentage).
# 4. Keep the dashboard time range as the window; the table then reads: per tool, calls, failures and the rate.
#
# If the pivot table in your Arize version does not accept saved custom metrics, use its own aggregation instead:
# dimension "attributes.tool.name" with COUNT of TOOL spans, and a second table (or widget filter) with
# "status_code" = 'ERROR' for the failed calls; the rate is the second divided by the first.
#
# A time series chart plots one line per saved metric, not per dimension value, so a line per tool needs one saved
# metric per tool: 2a with AND "attributes.tool.name" = '<tool name>' added, one copy per tool, all on one chart.
# Keep that for the few tools worth watching over time, and let the pivot table cover all of them.
