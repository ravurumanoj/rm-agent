# Route/response constants shared across the app.

import re

from app.services.call_descriptor import CitationField


DOCS_URL = "/docs"
REDOC_URL = "/redoc"
OPENAPI_URL = "/openapi.json"

HEALTH_STATUS_HEALTHY = "healthy"
HEALTH_STATUS_DEGRADED = "degraded"

# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------
AGENT_PORTFOLIO = "portfolio"
AGENT_CLIENT_INTERACTION = "client_interaction"
AGENT_ADMIN = "admin"
VALID_AGENTS = frozenset({AGENT_PORTFOLIO, AGENT_CLIENT_INTERACTION, AGENT_ADMIN})
AGENT_ORDER = (AGENT_PORTFOLIO, AGENT_CLIENT_INTERACTION, AGENT_ADMIN)

AGENT_DISPLAY_NAMES = {
    AGENT_PORTFOLIO: "Portfolio Insights",
    AGENT_CLIENT_INTERACTION: "Client Interaction",
    AGENT_ADMIN: "Administrative",
}

# What each agent is for (shown to the orchestrator) lives in app/prompts/agent_catalog.py.

# Per-agent outcome status
AGENT_STATUS_OK = "ok"
AGENT_STATUS_PARTIAL = "partial"
AGENT_STATUS_NO_DATA = "no_data"
AGENT_STATUS_ERROR = "error"

# Why an agent loop ended (ReAct reasons live in app/components/react/models.py)
AGENT_TERMINATED_SINGLE_CALL = "single_call"
AGENT_TERMINATED_TIMEOUT = "timeout"  # the agent's node ran past its time limit
# The agent had no tool to call: every connector it needs is missing or not connected for the user.
AGENT_TERMINATED_NO_TOOLS = "no_tools"
ADMIN_EXTERNAL_TOOL_NAME = "administrative_knowledge_agent"

# Models the admin agent may ask the CLM to answer with (sent as `language_model`). The first one is the
# default: if the RM picks a model not in this list, it falls back to the first instead of being refused.
# Names must match the CLM space's `switchableLanguageModels`, and `allowModelSwitching` must be enabled there.
# TO DISABLE: set this to (). No model is sent and the CLM space uses its own default.
ADMIN_ALLOWED_MODELS = ("gemma-4-31b-it", "mistral-medium-3-5-0")

# A data source can answer a call for several records by returning the records the RM may see, plus its own
# report on the rest. That report is lifted out of the payload (app/tools/mcp/results.py) and acted on
# (app/services/access_review.py), so the model does not have to spot it in a wall of JSON.
ACCESS_VALIDATION_KEY = "accessValidation"
INVALID_ACCOUNT_IDS_KEY = "invalidAccountIds"
# Tool text can point to one of its sources with this token; the output reducer replaces it with the [sourceN] marker.
SOURCE_REF_TOKEN = "[[ref:{source_id}]]"

# The label the final answer writes after every value the model calculated itself (app/prompts/final_agent.py),
# one space after the value. Not <sup>: Unique's chat keeps <sup> for citation numbers and hides anything else.
# TO SWITCH: point AI_GENERATED_MARKER at another style below, or write a new one here.
# Special characters are written as \u escapes: the same text at run time, but plain ASCII, so copying or merging
# the file by hand cannot garble them. Emoji above \uFFFF take 8 digits: "\U0001F916" is the robot face.
AI_GENERATED_INLINE_CODE = "`AI Generated`"  # a highlighted chip; its colours come from Unique's theme
# ᴬᴵ ᴳᵉⁿᵉʳᵃᵗᵉᵈ: Unicode superscript letters, no HTML
AI_GENERATED_SUPERSCRIPT = "\u1d2c\u1d35 \u1d33\u1d49\u207f\u1d49\u02b3\u1d43\u1d57\u1d49\u1d48"
# More styles to try: uncomment one and point AI_GENERATED_MARKER at it.
# AI_GENERATED_EMOJI = "\u2728 AI Generated"  # ✨ AI Generated: the emoji brings its own colour
# AI_GENERATED_EMOJI_CHIP = "`\u2728 AI Generated`"  # the same inside the chip
AI_GENERATED_COLOURED = '<span style="color:#7c3aed;font-style:italic">\u2728 AI Generated</span>'  # shows only if Unique allows inline styles
AI_GENERATED_MARKER = AI_GENERATED_COLOURED

# A value the JSON agent's data tools worked out exactly from the retrieved data, not the model: the evidence marks it
# AI_CALCULATED_EVIDENCE_LABEL (app/services/json_agent_reducer.py) and the final answer writes AI_CALCULATED_MARKER
# after it (app/prompts/final_agent.py). Values the model works out itself keep AI_GENERATED_MARKER.
# The sufficiency prompt (app/prompts/sufficiency.py) names the label as text: change it there too.
# TO SWITCH: point AI_CALCULATED_MARKER at another style below; it is set separately from AI_GENERATED_MARKER.
AI_CALCULATED_EVIDENCE_LABEL = "(AI calculated)"
AI_CALCULATED_INLINE_CODE = "`AI Calculated`"  # a highlighted chip; its colours come from Unique's theme
# "AI calculated" in Unicode superscript letters, no HTML (Unicode has no superscript capital C, so it is a small one)
AI_CALCULATED_SUPERSCRIPT = "\u1d2c\u1d35 \u1d9c\u1d43\u02e1\u1d9c\u1d58\u02e1\u1d43\u1d57\u1d49\u1d48"
# More styles to try: uncomment one and point AI_CALCULATED_MARKER at it.
# AI_CALCULATED_EMOJI = "\u2728 AI Calculated"  # sparkles + AI Calculated: the emoji brings its own colour
# AI_CALCULATED_EMOJI_CHIP = "`\u2728 AI Calculated`"  # the same inside the chip
AI_CALCULATED_COLOURED = '<span style="color:#7c3aed;font-style:italic">\u2728 AI Calculated</span>'  # shows only if Unique allows inline styles
AI_CALCULATED_MARKER = AI_CALCULATED_COLOURED

# ---------------------------------------------------------------------------
# Citations: what a tool call tells the RM about itself
# ---------------------------------------------------------------------------
CITATION_FIELDS = (
    CitationField(
        label="Account",
        slots={
            "v": (
                "accountid", "accountids", "accountnumber", "custodyaccountid", "custodyaccount",
                "portfolioid", "portfolioids", "portfolionumber",
            )
        },
        templates=("Account ids: {v}",),
        title_templates=("Account ids: {v}",),
        in_title=True,
    ),
    CitationField(
        label="Period",
        slots={
            "start": ("fromdate", "datefrom", "startdate", "periodstart", "from", "start", "since"),
            "end": ("todate", "dateto", "enddate", "periodend", "to", "end", "until"),
        },
        templates=("{start} to {end}", "from {start}", "until {end}"),
        title_templates=("{start} to {end}", "from {start}", "until {end}"),
        kind="date",
        in_title=True,
    ),
    CitationField(
        label="As of",
        slots={"v": ("asofdate", "asof", "valuationdate", "referencedate", "reportingdate", "positiondate")},
        templates=("as of {v}",),
        title_templates=("as of {v}",),
        kind="date",
        in_title=True,
    ),
    CitationField(
        label="Currency",
        slots={
            "v": (
                "currency", "currencycode",
            )
        },
        templates=("in {v}",),
        title_templates=("in {v}",),
        in_title=True,
    ),
    CitationField(
        label="Limit",
        slots={"v": ("limit", "top", "count", "pagesize", "maxresults", "maxrecords", "first", "take")},
        templates=("Up to {v}",),
        title_templates=("Up to {v}",),
        kind="number",
        in_title=True,
    ),
)
"""Fields a tool call's citation shows the RM, in display order.

A citation must say which call produced a figure: the tool, plus what sets this call apart (account, period,
currency, limit). Tools come from the MCP servers each turn, so no tool is named here. A field is shown if the call can
fill it, otherwise skipped. Resolver: app/services/call_descriptor.py.

A value is taken from, in order:
1. the response (what the server actually used; the portfolio agent omits dates, so the period is often only here);
2. the arguments the agent sent;
3. the default in the tool's input schema.
Nothing comes from a model, so a citation never states a period that was not asked for.

Field options:
- `slots`: placeholder -> keys that can fill it. Keys are normalized (lowercase, no separators), so "fromDate",
  "from_date" and "FROM-DATE" all match `fromdate`. Whole-key match only ("updatedAt" is not a period).
- `templates`: tried in order; the first with all placeholders filled wins (so "from 2025-01-01" still works
  with no end date). `title_templates` do the same for the short title and fall back to `templates`.
- `kind`: text | date | number. Formats the value ("2025-03-31T00:00:00Z" -> its day) and validates it; a date
  field rejects non-dates, which keeps the bare keys "from" and "to" safe (an email sender fills neither).
- `in_title`: also show the field in the title. The title keeps the fields that fit, whole, in this order.

Any *required* schema argument not claimed by a field above is added automatically, labelled from the schema.
Add an entry here only for a non-required value, or to control a label, order, format or title placement.

Example (performance tool, one account, one quarter):
    title    Performance — ACC-10023 · 2025-01-01→2025-03-31 · as of 2025-03-31 · in USD · limit 10
    details  Tool: Performance (Portfolio Analytics) · Account: ACC-10023 ·
             Period: 2025-01-01 to 2025-03-31 · As of: 2025-03-31 · Currency: USD · Limit: 10
"""

# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
INTENT_GREETING = "greeting"
INTENT_OUT_OF_SCOPE = "out_of_scope"
INTENT_UNSAFE = "unsafe"
INTENT_DATA_REQUEST = "data_request"
INTENT_NEEDS_CLARIFICATION = "needs_clarification"

EXEC_MODE_NONE = "none"
EXEC_MODE_SINGLE = "single"
EXEC_MODE_PARALLEL = "parallel"
EXEC_MODE_SEQUENTIAL = "sequential"

# Orchestrator phases; each phase uses its own prompt bundle.
PHASE_ROUTING = "routing"
PHASE_CLARIFICATION_FOLLOWUP = "clarification_followup"
PHASE_REPLAN = "replan"
PHASE_HUMAN_IN_THE_LOOP = "human_in_the_loop"

# Sufficiency verdicts
VERDICT_SUFFICIENT = "sufficient"
VERDICT_REPLAN = "replan"
VERDICT_ASK_HUMAN = "ask_human"
VERDICT_PARTIAL = "partial"

# ---------------------------------------------------------------------------
# Graph node names
# ---------------------------------------------------------------------------
NODE_ORCHESTRATOR = "orchestrator"
NODE_DIRECT_REPLY = "direct_reply"
NODE_SAFE_DECLINE = "safe_decline"
NODE_ASK_HUMAN = "ask_human"
NODE_STAGE_DISPATCH = "stage_dispatch"
NODE_PORTFOLIO_AGENT = "portfolio_agent"
NODE_CLIENT_INTERACTION_AGENT = "client_interaction_agent"
NODE_ADMIN_AGENT = "admin_agent"
NODE_STAGE_JOIN = "stage_join"
NODE_REDUCE_OUTPUTS = "reduce_outputs"
NODE_SUFFICIENCY = "sufficiency_check"
NODE_FINAL_AGENT = "final_agent"
# Delivers the administrative agent's own answer as the turn's answer (see ADMIN_DIRECT_ANSWER below). Always
# built into the graph; only the routing into it is switched.
NODE_ADMIN_DIRECT = "admin_direct"
# Built into the graph only when PARALLEL_SUFFICIENCY_AND_FINAL is on (see below).
NODE_FINAL_DRAFT = "final_draft"
NODE_RELEASE_GATE = "release_gate"

# Run the sufficiency check and the final answer at the same time instead of one after the other.
#
# False (default): reduce_outputs -> sufficiency_check -> final_agent. The answer is written after the check,
# so the check's findings always shape it.
# True: reduce_outputs -> {sufficiency_check, final_draft} -> release_gate. The draft is written from the
# evidence alone. If the verdict loops back (replan / ask_human) the draft is discarded and the turn returns
# to the orchestrator; otherwise the draft is released as the answer. Faster, but the check no longer
# influences the wording. Findings are still audited (app/services/query_audit.py). Enable only if you accept that.
PARALLEL_SUFFICIENCY_AND_FINAL = False

# Deliver the administrative agent's answer directly as the turn's answer, skipping the sufficiency check and
# the final agent. That agent makes one call to the firm's knowledge assistant, which already returns a cited
# answer, so reviewing and rewriting it only costs two extra LLM calls. Citations survive either way (source
# tokens become [sourceN] markers in app/services/output_reducer.py).
#
# True (default): stage_join -> admin_direct -> END.
# False: every turn takes stage_join -> reduce_outputs -> sufficiency_check -> final_agent.
#
# Only used when the plan has the administrative agent *alone*. Multi-agent plans need merging, so they take
# the normal route. So does an administrative run that failed, timed out or came back empty, because this path
# writes nothing itself and could not tell the RM what is missing. See app/graph/direct_answer.py.
ADMIN_DIRECT_ANSWER = True

AGENT_TO_NODE = {
    AGENT_PORTFOLIO: NODE_PORTFOLIO_AGENT,
    AGENT_CLIENT_INTERACTION: NODE_CLIENT_INTERACTION_AGENT,
    AGENT_ADMIN: NODE_ADMIN_AGENT,
}

# Nodes shown as steps in the Unique chat UI; other nodes stay internal. The RM reads these, so they are plain
# progress text, not system names. A step opens with what is being done and, when the node finishes, is
# replaced by what it found (see describe_* in app/graph/nodes and the shared wording in
# app/graph/step_text.py).
STEP_ORCHESTRATOR_NAME = "Reading your question and deciding what to do"
STEP_EVIDENCE_NAME = "Going through everything that came back"
STEP_SUFFICIENCY_NAME = "Checking the answer covers your question"
STEP_FINAL_AGENT_NAME = "Writing your response"


def agent_step_name(agent: str) -> str:
    """Name of an agent as shown in the chat steps, e.g. "Administrative Agent"."""
    return f"{AGENT_DISPLAY_NAMES.get(agent, agent)} Agent"


STEP_LABELS = {
    NODE_ORCHESTRATOR: STEP_ORCHESTRATOR_NAME,
    NODE_PORTFOLIO_AGENT: f"{agent_step_name(AGENT_PORTFOLIO)}: looking up portfolio data",
    NODE_CLIENT_INTERACTION_AGENT: f"{agent_step_name(AGENT_CLIENT_INTERACTION)}: looking up meetings, calls and emails",
    NODE_ADMIN_AGENT: f"{agent_step_name(AGENT_ADMIN)}: searching the firm's policies and procedures",
    NODE_REDUCE_OUTPUTS: STEP_EVIDENCE_NAME,
    NODE_SUFFICIENCY: STEP_SUFFICIENCY_NAME,
    NODE_FINAL_AGENT: STEP_FINAL_AGENT_NAME,
    # The administrative fast path writes no answer of its own, but it is where the response is put together
    # and handed over, so the RM sees the same step as on any other turn (ADMIN_DIRECT_ANSWER).
    NODE_ADMIN_DIRECT: STEP_FINAL_AGENT_NAME,
    # In parallel mode the draft is written while the check's step is still showing, and the gate decides
    # whether the draft becomes the answer. So the gate carries the step: the RM is never told the response is
    # ready for a draft that may be discarded. final_draft itself shows no step (it is not in this map).
    NODE_RELEASE_GATE: STEP_FINAL_AGENT_NAME,
}

# How a turn ended
OUTCOME_ANSWER = "answer"
OUTCOME_GREETING = "greeting"
OUTCOME_DECLINED = "declined"
OUTCOME_CLARIFICATION = "clarification"
OUTCOME_DEGRADED = "degraded"  # the final answer could not be generated; a safe disclaimer was sent
# The turn ran out of time, so the answer was written from the evidence gathered so far and says which lookups
# never finished (app/graph/salvage.py).
OUTCOME_TIMEOUT_PARTIAL = "timeout_partial"

# Fixed replies, used only when the LLM could not produce a valid one (graceful degradation; never invented facts).
FALLBACK_CLARIFICATION_QUESTION = (
    "Sorry, I couldn't work out exactly what you need. Could you rephrase your request and include the client "
    "and the portfolio or account IDs it concerns?"
)
FALLBACK_FINAL_ANSWER = (
    "I couldn't put together a reliable answer right now, so I'm not showing partial or unverified figures. "
    "Please try again in a few minutes."
)
FALLBACK_TURN_FAILURE = (
    "Sorry, I couldn't complete your request right now because a service I depend on is unavailable. "
    "Please try again in a few minutes."
)
# Reply when the RM pressed Stop. The timeout reply is built in app/graph/step_text.py (it lists what was cut).
FALLBACK_TURN_CANCELLED = "You stopped this request, so I didn't finish the answer. Ask again whenever you're ready."

GRAPH_RECURSION_LIMIT = 60

# When a turn runs out of time, answer from what was gathered instead of only saying it timed out: the final
# agent gets the evidence collected so far and writes the answer it supports, stating which lookups never
# finished. Switch off to go back to the plain timeout reply (app/graph/step_text.py: timeout_reply).
TURN_TIMEOUT_SALVAGE_ENABLED = True
# Seconds held back from TURN_TIMEOUT_SECONDS for that answer, so writing it fits inside the turn's limit
# instead of running past it. The graph therefore gets TURN_TIMEOUT_SECONDS minus this. Held back only while
# salvage is on; when off, the graph gets the whole limit.
TURN_SALVAGE_RESERVE_SECONDS = 45.0

# ---------------------------------------------------------------------------
# Human in the loop (interactive form cards; app/services/hitl.py)
# ---------------------------------------------------------------------------
# The RM is asked inside the turn, with a form card in the chat, instead of the turn ending on the question.
# Switch off to go back to that: every ask then falls through to the old "question as the reply" path.
HITL_ENABLED = True
# Two expiries, because picking an option is much quicker than typing an answer.
HITL_OPTIONS_TIMEOUT_SECONDS = 120.0  # choices only
HITL_TEXT_TIMEOUT_SECONDS = 180.0  # a free-text field is offered
HITL_POLL_INTERVAL_SECONDS = 2.0  # we are not told when the RM answers, so the card is polled

# Caps so a turn cannot be held open forever. RUN_STALE_AFTER_SECONDS (900) is the ceiling: a turn older than
# that is re-claimed by the recovery sweeper, so the worst case here stays well below it
# (255s graph budget + 360s waiting = 615s).
HITL_MAX_ROUNDS_PER_TURN = 2
HITL_MAX_TOTAL_WAIT_SECONDS = 360.0

HITL_TOOL_NAME = "rm_agent"  # shown on the card as the tool that is asking
HITL_STEP_KEY = "hitl"  # key of the progress step kept open while the card is up
HITL_STEP_TEXT = "Waiting for your answer"
# Form field names; the answer comes back under these keys in the elicitation's responseContent.
HITL_FIELD_CHOICE = "choice"
HITL_FIELD_NOTES = "notes"
HITL_FIELD_ANSWER = "answer"  # the fallback template's single free-text field
HITL_TEXT_LABEL = "Anything to add?"

# Where a resolved answer came from
HITL_SOURCE_RM = "rm"  # the RM answered the card
HITL_SOURCE_DEFAULT = "default"  # nobody answered in time and the question had a safe default
HITL_SOURCE_NONE = "none"  # nobody answered and there was no default, or no card could be raised
HITL_SOURCE_DECLINED = "declined"  # the RM dismissed the card

# ---------------------------------------------------------------------------
# Limits (env-tunable counterparts live in app/config.py)
# ---------------------------------------------------------------------------
HANDOFF_MAX_CHARS = 25000

LLM_PROVIDER_UNIQUE = "unique_ai"
LLM_PROVIDER_OPENAI = "openai"
# Order in which the other providers are checked for a model, after the configured LLM_PROVIDER
LLM_PROVIDER_ORDER = (LLM_PROVIDER_UNIQUE, LLM_PROVIDER_OPENAI)
VALID_LLM_PROVIDERS = frozenset(LLM_PROVIDER_ORDER)

HISTORY_BLOCK_MAX_CONTENT_LEN = 20000

# How much of a payload (prompts, replies, tool results) log lines show; see LOG_PAYLOAD_MODE in app/config.py
LOG_PAYLOAD_MODE_SHORT = "short"
LOG_PAYLOAD_MODE_FULL = "full"

SSE_RESPONSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}

CORRELATION_ID_HEADER = "X-Correlation-ID"

# ---------------------------------------------------------------------------
# MCP arguments the app fills itself (app/tools/mcp/provider.py)
# ---------------------------------------------------------------------------
# If a tool's input schema declares one of these arguments, it gets THIS flow's correlation id, whatever the
# model sent: the id must tie the call back to the turn that made it, and a model can only invent one.
# Names are matched normalized (lowercase, separators removed), so "correlationId", "correlation_id",
# "Correlation-ID" and "CORRELATIONID" all match `correlationid`. If a server uses a spelling not listed,
# add it here; nothing else needs to change.
MCP_CORRELATION_ID_ARGUMENTS = ("correlationid", "xcorrelationid")

# ---------------------------------------------------------------------------
# Client contact mappings (account id -> client email), private to one RM
# ---------------------------------------------------------------------------
# Shape check only, shared by the schema, the contact service and the mailbox tool. The check that actually
# protects a mailbox is that the address appears verbatim in the RM's message (app/services/contacts.py).
EMAIL_PATTERN = re.compile(r"[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+")

# What the RM wants done with a mapping they typed. "add" is also the default for anything ambiguous
# ("use x@y.com for 1111"), because an add that clashes with a stored address asks the RM instead of guessing.
CONTACT_INTENT_ADD = "add"
CONTACT_INTENT_UPDATE = "update"
CONTACT_INTENT_DELETE = "delete"
CONTACT_INTENTS = (CONTACT_INTENT_ADD, CONTACT_INTENT_UPDATE, CONTACT_INTENT_DELETE)

# ---------------------------------------------------------------------------
# Compliance audit trail (table query_audit)
# ---------------------------------------------------------------------------
# What the sufficiency check flagged, as reportable categories instead of free text. Counting flags shows that
# something was caught; naming the kind makes it alertable.
GUARDRAIL_ADVICE = "advice"  # advice or a recommendation the assistant must not give
GUARDRAIL_COMPLIANCE_DECISION = "compliance_decision"  # a compliance or suitability judgement
GUARDRAIL_EXCLUDED_CHANNEL = "excluded_channel"  # chat or in-person meetings, which are out of scope
GUARDRAIL_NON_ENTITLED = "non_entitled"  # records outside the RM's entitlement or the request's scope
GUARDRAIL_OUTSIDE_INFORMATION = "outside_information"  # anything not grounded in the retrieved evidence
GUARDRAIL_UNLABELLED_CALCULATION = "unlabelled_calculation"  # a derived figure presented as retrieved
GUARDRAIL_CATEGORIES = (
    GUARDRAIL_ADVICE,
    GUARDRAIL_COMPLIANCE_DECISION,
    GUARDRAIL_EXCLUDED_CHANNEL,
    GUARDRAIL_NON_ENTITLED,
    GUARDRAIL_OUTSIDE_INFORMATION,
    GUARDRAIL_UNLABELLED_CALCULATION,
)

# Where the turn came in from. Separates real RM traffic from the test endpoints in the audit trail.
ENTRYPOINT_WEBHOOK = "webhook"
ENTRYPOINT_AGENT_CHAT = "agent_chat"
ENTRYPOINT_AGENT_STREAM = "agent_stream"
ENTRYPOINT_RECOVERY = "recovery"

# Fields that trigger a warning when they cannot be filled. An audit row missing any of them is still
# written, but the gap is logged instead of passing silently.
AUDIT_IMPORTANT_FIELDS = ("correlation_id", "user_id", "chat_id", "intent", "outcome", "status", "model")

# ---------------------------------------------------------------------------
# Data retention (app/services/retention.py)
# ---------------------------------------------------------------------------
# Rows older than these limits are deleted by the retention sweeper. It is all best-effort: a failed sweep is
# logged and retried on the next pass, and never blocks a turn.
CHAT_SUMMARY_RETENTION_DAYS = 365
# Account-to-email mappings. Measured from updated_at, which is refreshed whenever the RM states the mapping
# again. A mapping that is only read and never restated expires a year after it was given.
CLIENT_CONTACT_RETENTION_DAYS = 365
# The compliance audit trail. Check this against the client's own policy: banks often require years, not one.
QUERY_AUDIT_RETENTION_DAYS = 365
# An interrupted run that nobody resumed within this window is dead for good, so its row is purged.
GRAPH_CHECKPOINT_RETENTION_DAYS = 1
# How often the retention sweep runs; it also runs once at startup.
RETENTION_SWEEP_INTERVAL_HOURS = 24
# Rows deleted per statement, so a large purge never holds a long lock on a live table.
RETENTION_DELETE_BATCH_SIZE = 5000

# ---------------------------------------------------------------------------
# Crash recovery of interrupted turns (app/services/recovery.py)
# ---------------------------------------------------------------------------
RUN_STATUS_RUNNING = "running"
RUN_STATUS_RESUMING = "resuming"
# Terminal states. The row is kept, not deleted, so a finished turn can still be inspected or audited; the
# retention sweep removes it after GRAPH_CHECKPOINT_RETENTION_DAYS. None of these is ever picked up for resume.
RUN_STATUS_COMPLETED = "completed"
RUN_STATUS_CANCELLED = "cancelled"  # the RM pressed Stop; kept apart from a failure so the record stays accurate
RUN_STATUS_TIMED_OUT = "timed_out"  # a node or the turn ran past its limit
RUN_STATUS_FAILED = "failed"
TERMINAL_RUN_STATUSES = (RUN_STATUS_COMPLETED, RUN_STATUS_CANCELLED, RUN_STATUS_TIMED_OUT, RUN_STATUS_FAILED)

# A run whose heartbeat is older than this lost the pod that owned it, so it may be resumed. Kept above
# TURN_TIMEOUT_SECONDS (300s) so a slow but live turn is never mistaken for a dead one.
RUN_STALE_AFTER_SECONDS = 900.0
# How often the recovery sweeper looks for stale runs; it also runs once at startup.
RUN_RECOVERY_INTERVAL_SECONDS = 300.0
# Resume attempts before a run is marked failed and left for the purge, so a run that kills its pod cannot
# take down every pod that picks it up.
MAX_RESUME_ATTEMPTS = 2
# A claim older than this is treated as abandoned and may be taken over (the claiming pod died mid-resume).
RUN_CLAIM_EXPIRY_SECONDS = 1800.0

# ---------------------------------------------------------------------------
# Blocking provider calls (app/utils/blocking.py)
# ---------------------------------------------------------------------------
# The Unique SDK is synchronous: every LLM and MCP tool call holds a thread while it waits on HTTP. Each gets
# its own pool, so they don't compete for asyncio's small default executor (min(32, cpu_count + 4), about 5-6
# workers on a small container) and delay database writes, tool calls and the Stop poll.
#
# Sized for the app's own concurrency, not the cores. The threads only wait on sockets, so a spare worker costs
# a thread stack, while a missing one makes a call silently queue. Threads are created on demand.
#   LLM: 3 agents in parallel, each with one ReAct call plus a map-reduce fan-out (MAP_REDUCE_MAX_PARALLEL),
#   plus the evidence step's own fan-out.
#   MCP: AGENT_MAX_PARALLEL_TOOL_CALLS (8) per agent, across parallel agents.
LLM_BLOCKING_POOL_WORKERS = 48
MCP_BLOCKING_POOL_WORKERS = 32

# asyncio's default executor, used via asyncio.to_thread for database calls, state serialisation, the
# elicitation poll while a card is open, and the Unique streaming helpers. Set explicitly at startup
# (app/main.py) because Python's default depends on the core count, not on the app's real load.
DEFAULT_EXECUTOR_WORKERS = 32

# Time a map-reduce keeps back from its deadline to merge and return what it has. Otherwise the node's limit
# would cancel it mid-call and lose every extract already paid for.
MAP_REDUCE_BUDGET_RESERVE_SECONDS = 20.0

# Parallel calls per map-reduce when MAP_REDUCE_MAX_PARALLEL is not set. Higher than that setting's own
# default of 4, which dates from when all blocking calls shared one 5-6 thread pool. With the pools above,
# chunks of a large result really run together. A value in .env still wins, up or down (e.g. to stay under a
# provider's rate limit).
MAP_REDUCE_DEFAULT_PARALLEL = 8

# The JSON agent in place of map-reduce for the portfolio agent's tool results, when JSON_AGENT_ENABLED (app/config.py)
# is on. Settings of the agent itself: app/services/json_agent_reducer.py.
# When it runs:
#   "size": only when a result, or a step's results together, is too large (the map-reduce size check).
#   "always": on every step's results, whatever their size.
JSON_AGENT_TRIGGER_SIZE = "size"
JSON_AGENT_TRIGGER_ALWAYS = "always"
JSON_AGENT_TRIGGER = JSON_AGENT_TRIGGER_SIZE
# What it gets once triggered:
#   "all_at_once": every result not condensed yet, large and small, in one run (5 results -> one run over all 5).
#   "per_tool": one run per result, up to 5 at a time: only the large ones (the rest stay as they are), or every
#   result with the "always" trigger. Switch to it when one run over everything is too large or too slow.
JSON_AGENT_INPUT_MODE_ALL_AT_ONCE = "all_at_once"
JSON_AGENT_INPUT_MODE_PER_TOOL = "per_tool"
JSON_AGENT_INPUT_MODE = JSON_AGENT_INPUT_MODE_ALL_AT_ONCE
# A large result the JSON agent fails on completely (an error, no answer, too little time left): True condenses it
# with map-reduce instead, False leaves it as it is. A large result that is not JSON always goes to map-reduce.
JSON_AGENT_FALLBACK_TO_MAP_REDUCE = True
# How many steps the portfolio agent may take while the JSON agent is on; it replaces MAX_AGENT_ITERATIONS for that
# agent. After the last step's tool calls the JSON agent condenses them and the run ends there: its analysis is the
# agent's findings, so no further reasoning step and no forced summary are made.
#   1: fetch once, analyse, go to the next node. The fastest, and what the agent's own prompt asks for anyway.
#   2 or 3: the agent may look at the analysis and fetch what is still missing; each extra step costs one LLM call
#   here and, when it brings back more data, another JSON agent run.
#   0: no override - the usual loop, MAX_AGENT_ITERATIONS steps, ending in the forced summary.
JSON_AGENT_MAX_STEPS = 1
# A run that stops before writing its answer (time, an error) still has what its data tools returned. True passes
# those figures to the next node, saying why the run stopped; False leaves the result to the map-reduce fallback.
JSON_AGENT_SALVAGE_PARTIAL = True
# Below this many tokens, results are left exactly as they are - in "all_at_once" mode, measured over the results
# of the run together. Data this small is already readable by the later steps, and a full agent run over it costs
# far more than it saves (a 272-token result once took 8 LLM calls and 121k tokens). Results large enough to need
# condensing are always run, whatever this says, because they cannot be passed on as they are.
JSON_AGENT_MIN_TOKENS = 1000

# Time limit for one LLM call. Without it, only the node or turn deadline stops a hung call, and that arrives
# as a cancellation (a BaseException): never retried, no fallback to the next model, and the whole step fails.
# As a timeout it is an ordinary failure, so the router moves straight to the next model.
# Not retried on the same model (see LLMRouter._invoke_one): a model silent this long won't answer the same
# prompt faster.
LLM_CALL_TIMEOUT_SECONDS = 180.0
# A call is cut shorter still if its node would end first. A call failing inside the node leaves the step with
# everything gathered so far; a node cancelled by its deadline reports no data at all (an agent can work two
# minutes and return nothing). The reserve is the time the step keeps to finish up.
LLM_CALL_DEADLINE_RESERVE_SECONDS = 10.0
LLM_CALL_MIN_TIMEOUT_SECONDS = 5.0

# Checkpoint saves run in the background so a turn never waits on the database (app/graph/runner.py). This is
# how long closing a run waits for them before marking the row terminal. Generous on purpose: it is reached
# only when the database is already in trouble, and an unfinished save can't harm the row either way
# (checkpoint_store.save_checkpoint only updates a live run).
CHECKPOINT_DRAIN_TIMEOUT_SECONDS = 10.0
