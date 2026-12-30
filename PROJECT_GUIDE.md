# rm-agent

Agentic FastAPI backend for Relationship Managers (RMs). It answers RM questions about portfolios, client
interactions and administrative topics, grounded in tool data with citations. It is reached through its own REST/SSE
API or as a Unique AI external module (webhook).

---

## 1. Quick start

Requirements: Python 3.14 and [uv](https://docs.astral.sh/uv/) (recommended) or pip. Run every command from the
project root.

```powershell
# 1. Install dependencies (uv also installs the dev tools: pytest, ruff, httpx)
uv sync --extra unique

# 2. Create your settings file and fill in the Unique credentials (section 5)
Copy-Item .env.example .env

# 3. Start the server
uv run main.py

# 4. Check it is up
curl http://127.0.0.1:8000/health
```

Open the interactive API docs at http://127.0.0.1:8000/docs (ReDoc: `/redoc`, schema: `/openapi.json`).

Install with pip instead of uv:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[unique]"
pip install pytest pytest-asyncio httpx ruff   # dev tools, only needed for tests
python main.py
```

Optional extras (combine as needed, e.g. `uv sync --extra unique --extra openai`, or `uv sync --all-extras`):

| Extra | Installs | Needed when |
|---|---|---|
| `unique` | `unique-sdk` | `LLM_PROVIDER=unique_ai`, webhook replies, chat history, admin agent (normal setup) |
| `openai` | `langchain-openai` | `LLM_PROVIDER=openai` (OpenAI-compatible LLM as a service) |
| `phoenix` | `arize-phoenix` + OpenTelemetry | running a local Phoenix trace viewer (`phoenix serve`) |

---

## 2. Running the app

### 2.1 Command-line options

`main.py` takes these options. Every one is optional. When an option is not given, the value comes from the env
file (or the code default).

| Option | Example | What it does |
|---|---|---|
| `--env-file PATH` | `--env-file .env.local` | Load settings from this file instead of `.env` in the project root. A relative path is resolved from the current directory. |
| `--host HOST` | `--host 127.0.0.1` | Interface to bind. `0.0.0.0` = reachable from other machines, `127.0.0.1` = this machine only. Overrides `HOST`. |
| `--port PORT` | `--port 8010` | Port to listen on. Overrides `PORT`. |
| `--log-level LEVEL` | `--log-level debug` | `critical`, `error`, `warning`, `info`, `debug` or `trace`. Overrides `LOG_LEVEL`. |
| `--debug` | `--debug` | Sets `DEBUG=true` for this run only (FastAPI debug mode). |
| `--reload` | `--reload` | Restart automatically when code changes (development). Overrides `RELOAD`. |
| `--no-reload` | `--no-reload` | Force auto-reload off, even if `RELOAD=true`. |

### 2.2 Common ways to start

```powershell
# Defaults from .env
uv run main.py

# Explicit host, port, log level, auto-reload
uv run main.py --host 0.0.0.0 --port 8000 --log-level debug --reload

# A different env file (e.g. one per environment) on another port
uv run main.py --env-file .env.local --port 8010

# Same with plain Python (inside the activated venv)
python main.py --env-file .env.uat --host 127.0.0.1 --port 9000

# Installed console script (same options as main.py)
uv run rm-agent --port 8010
```

Running uvicorn directly (it does not accept `--env-file`; set `APP_ENV_FILE` instead):

```powershell
$env:APP_ENV_FILE = ".env.local"
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### 2.3 Where a setting's value comes from

From highest to lowest priority:

1. Command-line option (`--host`, `--port`, `--log-level`, `--debug`, `--reload` / `--no-reload`)
2. Environment variable of the process, e.g. `$env:PORT = "8010"` in the current PowerShell session
3. The env file: `--env-file`, else `APP_ENV_FILE`, else `.env` in the project root
4. The default in `app/config.py`

So any setting in section 5 can be changed for one run without editing the file:

```powershell
$env:LOG_FORMAT = "text"; $env:SSE_ENABLED = "true"; uv run main.py
```

Environment variables stay set for the whole PowerShell session. Remove one with `Remove-Item Env:LOG_FORMAT`.

> When you change the port, also change `SSE_WEBHOOK_URL` if the SSE listener is on (section 3). It must point at
> the port this app listens on.

### 2.4 Docker

```powershell
docker build -t rm-agent .
docker run --rm -p 8000:8000 --env-file .env rm-agent
# Fewer workers (default 4); use 1 when SSE_ENABLED=true (section 3.4)
docker run --rm -p 8000:8000 --env-file .env -e WEB_CONCURRENCY=1 rm-agent
```

The image runs gunicorn with uvicorn workers on port 8000. `WEB_CONCURRENCY` sets the number of workers.

### 2.5 What a healthy start looks like

The startup log shows:
- `[STARTUP] configuration_loaded`, with the provider, model, port and feature flags in use.
- `[STARTUP] settings_incomplete ... missing=...`, which lists the required settings that are empty. The app
  still starts, but the affected features fail.
- `[STARTUP] database disabled (POSTGRES_ENABLED=false)` or `initialised`.
- `[STARTUP] sse_listener_disabled` or `sse_listener_starting` (section 3).

Logs go to the console and to `logs/app.log` (JSON by default; set `LOG_FORMAT=text` for readable lines locally).

---

## 3. Connecting to Unique locally (SSE listener)

In production, Unique calls this app's webhook `POST /relationship-manager/webhook`. On a laptop, Unique cannot reach
`localhost`, so the app subscribes to Unique's **Event Socket** (Server-Sent Events) instead. It forwards each event
to its own webhook. No ngrok or public URL is needed.

```text
Unique chat ──(event)──> Unique Event Socket (SSE) ──> SSE listener ──POST──> /relationship-manager/webhook ──> agent
                                                                                                          └──> reply written to the Unique chat
```

There are two ways to run the listener. Use **one** of them, not both.

### 3.1 Option A (recommended): built-in listener, started with the app

1. Set these in your env file:

   ```env
   # Unique credentials (also used for the LLM and the chat replies)
   UNIQUE_API_BASE_URL=https://gateway.<tenant>.unique.app/public/chat
   UNIQUE_APP_ID=<app id>
   UNIQUE_APP_KEY=<app key>
   UNIQUE_COMPANY_ID=<company id>
   UNIQUE_USER_ID=<user id>
   UNIQUE_MODEL_NAME=AZURE_GPT_4o_2024_1120

   # Forwarded events are not signed, so verification must be off
   UNIQUE_WEBHOOK_VERIFY_SIGNATURE=false

   # Built-in SSE listener
   SSE_ENABLED=true
   SSE_URL=https://gateway.<tenant>.unique.app/public/event-socket/events/stream
   SSE_SUBSCRIPTIONS=unique.chat.external-module.chosen
   SSE_WEBHOOK_URL=http://127.0.0.1:8000/relationship-manager/webhook
   SSE_ASSISTANT_ID=            # optional: only handle events of this assistant/space
   SSE_MAX_CONCURRENT=10
   ```

   `SSE_URL` has no query string; the app adds `?subscriptions=` from `SSE_SUBSCRIPTIONS`.

2. Start the app:

   ```powershell
   uv run main.py
   ```

3. In the Unique UI, open the space that uses this external module and send a message. If you set
   `UNIQUE_WEBHOOK_EXPECTED_MODULE_NAME`, the module name must match it.

4. Follow it in the log:

   | Log line | Meaning |
   |---|---|
   | `[SSE] listener_started` | Listener task is running |
   | `[SSE] connected status=200` | Subscribed to the Event Socket |
   | `[SSE] forwarded event=... handled=True` | Event passed to the webhook and accepted |
   | `[SSE] event_ignored reason=other_assistant` | Filtered out by `SSE_ASSISTANT_ID` |
   | `[WEBHOOK] accepted ... model=...` | Turn started (with the model chosen in Unique, if any) |
   | `[WEBHOOK] handled chat_id=... duration_ms=...` | Reply written to the Unique chat |
   | `[WEBHOOK] ignored reason=...` | Event not answered (unsupported event, other module, duplicate, empty text) |
   | `[SSE] connect_rejected status=401/403` | Wrong `UNIQUE_APP_KEY` / `UNIQUE_APP_ID` / `UNIQUE_COMPANY_ID` |
   | `[SSE] connection_error` | Wrong `SSE_URL`, proxy or certificate problem; retried every 5 s |

The Event Socket closes connections after about 10 minutes. The listener reconnects by itself after 9 minutes
(`[SSE] reconnecting`).

### 3.2 Option B: standalone forwarder script

Use this when you want to see the events in a separate terminal, or when the app runs without `SSE_ENABLED`. Keep
`SSE_ENABLED=false` so events are not forwarded twice.

```powershell
# Terminal 1: the app
uv run main.py

# Terminal 2: the forwarder (reads UNIQUE_APP_KEY, UNIQUE_APP_ID, UNIQUE_COMPANY_ID, UNIQUE_API_BASE_URL from .env)
python scripts/unique_event_socket_dropin.py --subscriptions unique.chat.external-module.chosen
```

| Option | Default | Purpose |
|---|---|---|
| `--env-file` | `.env` | Env file to read the Unique credentials from |
| `--subscriptions` | `unique.chat.external-module.chosen` | Comma-separated event names |
| `--local-webhook-url` | `http://127.0.0.1:8000/relationship-manager/webhook` | Where to forward events (change it if the app runs on another port) |
| `--stream-url` | derived from `UNIQUE_API_BASE_URL` | Full Event Socket URL, if derivation does not fit your tenant |
| `--api-key`, `--app-id`, `--company-id`, `--unique-api-base-url` | from the env file | Override single credentials |
| `--max-events N` | `0` (unlimited) | Stop after N events (quick checks) |

Examples:

```powershell
python scripts/unique_event_socket_dropin.py --env-file .env.local --local-webhook-url http://127.0.0.1:8010/relationship-manager/webhook
python scripts/unique_event_socket_dropin.py --stream-url https://gateway.<tenant>.unique.app/public/event-socket/events/stream --max-events 3
```

### 3.3 Testing the webhook without Unique

Post an event yourself. With signature verification off, any well-formed event is accepted. The reply is written
back to the Unique chat, so `chatId`/`assistantId` must be real for the write-back to succeed.

```powershell
$body = @'
{
  "id": "evt_test_1",
  "event": "unique.chat.external-module.chosen",
  "userId": "<user id>",
  "companyId": "<company id>",
  "payload": {
    "name": "<module name>",
    "chatId": "<chat id>",
    "assistantId": "<assistant id>",
    "userMessage": {"id": "<user message id>", "text": "How is portfolio PF-1001 performing this quarter?"},
    "assistantMessage": {"id": "<assistant message id>"},
    "configuration": {"customerId": "CUST001"},
    "modelChoice": "AZURE_GPT_4o_2024_1120"
  }
}
'@
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/relationship-manager/webhook -ContentType "application/json" -Body $body
```

The webhook responds right away with `{"success": true, "handled": true}` and answers in the background. Sending the
same `id` again returns `duplicate_event`. Change `id` for every test.

### 3.4 How the webhook handles an event

- **Events answered:** `unique.chat.external-module.chosen` and `unique.chat.user-message.created`. All others are
  acknowledged and ignored.
- **Module filter:** if `UNIQUE_WEBHOOK_EXPECTED_MODULE_NAME` is set, external-module events whose `payload.name`
  differs are ignored.
- **Model per turn:** if the payload carries `modelChoice` (the model the user picked in Unique, either a name or
  an object with `name`), that model is the primary for every LLM call of the turn. The configured models
  (`UNIQUE_MODEL_NAME`, `LLM_FALLBACK_MODELS`) stay as fallbacks. Without `modelChoice` the configured models are
  used.
- **Request context:** `payload.configuration.customerId` becomes the client in scope. `portfolioId` is passed
  along as well.
- **Duplicates:** Unique re-delivers slow events, so event ids already accepted in the last 10 minutes are ignored.
  This check is per process. With several gunicorn workers and `SSE_ENABLED=true`, every worker starts its own
  listener, so run a single worker (`WEB_CONCURRENCY=1`) when the listener is on.
- **Tracing:** the HTTP delivery is not traced (the log covers it). The turn answered in the background is one trace
  of its own: history load, graph and reply delivery under one `query` root span (section 7).

---

## 4. API endpoints

| Method and path | Purpose |
|---|---|
| `GET /health` | Liveness, with the database state (`ok`, `unreachable`, `disabled`) |
| `POST /agent/chat` | One RM turn: `{"session_id", "message", "metadata"}` → reply, citations, evaluations |
| `POST /agent/stream` | Same turn, streamed as Server-Sent Events |
| `POST /relationship-manager/webhook` | Unique webhook (section 3) |
| `GET /agent/llm/models` | `{"default_provider", "default_model", "providers": [{"provider", "source", "models": [{"model", "configured"}], "error"}]}`. `unique_ai` lists the Unique platform's models (config only, with `error`, when Unique is unreachable); `openai` (LLMaaS) lists its configured models |
| `POST /agent/llm/query` | `{"query": "...", "model": "optional", "provider": "unique_ai\|openai, optional"}` → `{"response", "model", "provider", "latency_ms"}`. No model: the provider's configured model; no provider: the one that lists the model in config. No fallback; 400 for an unknown provider, 502 when the call fails |

Example chat request:

```powershell
$body = '{"session_id": "s-001", "message": "Compare portfolios PF-1001 and PF-2002 for last quarter", "metadata": {"client_id": "CUST001"}}'
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/agent/chat -ContentType "application/json" -Body $body
```

Every response carries an `X-Correlation-ID` header. Send your own to follow a request across systems (section 7).

---

## 5. Configuration reference

All settings are read from the env file (section 2.3) and are defined, with defaults, in `app/config.py`. Start from
`.env.example`; its sample values can differ from the code defaults. Names are case-sensitive. Booleans accept
`true`/`false`.

### 5.1 Server

| Setting | Default | Purpose |
|---|---|---|
| `HOST` | `0.0.0.0` | Interface to bind (`--host` overrides) |
| `PORT` | `8000` | Port (`--port` overrides) |
| `LOG_LEVEL` | `info` | Log verbosity (`--log-level` overrides) |
| `RELOAD` | `false` | Auto-reload on code changes (`--reload` / `--no-reload` override) |
| `DEBUG` | `false` | FastAPI debug mode (`--debug` overrides) |
| `BACKEND_CORS_ORIGINS` | `[]` | Browser origins allowed to call the API, as a JSON list: `["http://localhost:3000"]`. `*` is rejected. |
| `APP_NAME`, `VERSION`, `DESCRIPTION` | | Shown in the API docs, logs and traces |

### 5.2 LLM provider and model

| Setting | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `unique_ai` | `unique_ai`: models through Unique (`unique_sdk.ChatCompletion`). `openai`: any OpenAI-compatible LLM service. |
| `UNIQUE_MODEL_NAME` | | Primary model when `LLM_PROVIDER=unique_ai`, e.g. `AZURE_GPT_4o_2024_1120` (list them with `GET /agent/llm/models`) |
| `LLMAAS_BASE_URL` | | `openai` provider: endpoint, usually ending in `/v1` (required) |
| `LLMAAS_API_KEY` | | `openai` provider: key supplied by the client (required) |
| `LLMAAS_MODEL` | | `openai` provider: model name (required) |
| `LLMAAS_TEMPERATURE` | `0.3` | `openai` provider: sampling temperature |
| `LLMAAS_MAX_TOKENS` | `60000` | `openai` provider: max output tokens |
| `LLM_FALLBACK_MODELS` | | Comma-separated models tried in order when the primary fails |
| `UNIQUE_MODELS` | | Comma-separated models served by Unique (`UNIQUE_MODEL_NAME` is always included) |
| `LLMAAS_MODELS` | | Comma-separated models served by LLMaaS (`LLMAAS_MODEL` is always included) |
| `LLM_MAX_RETRIES` | `2` | Retries per model for temporary errors (timeout, connection drop, 5xx, 429) |
| `LLM_RETRY_BASE_DELAY` | `1.0` | First retry wait in seconds |
| `LLM_RETRY_BACKOFF_MULTIPLIER` | `2.0` | Wait grows by this factor per retry |
| `LLM_RETRY_MAX_DELAY` | `30.0` | Upper bound of a retry wait |
| `RETRY_JITTER_RATIO` | `0.25` | Random spread on every retry wait (LLM, tools, admin agent), so parallel calls do not retry in lockstep |
| `NODE_MODEL_OVERRIDES` | `{}` | JSON object pinning one graph node to its own model, keyed exactly like `NODE_TIMEOUT_OVERRIDES`, e.g. `{"final_agent": "mistral-medium-3-5-0"}`. A node with no entry keeps the normal order. Empty: nothing changes anywhere |

Model order for a call: the node's own model from `NODE_MODEL_OVERRIDES` (if set) → the webhook's `modelChoice`
(if sent) → primary model → `LLM_FALLBACK_MODELS`. A node override only moves its model to the front, so the
fallback chain behind it is unchanged: if that model fails, the rest are still tried in order.
Each model goes to `LLM_PROVIDER` if that provider lists it, else to the other provider that lists it; a model
neither lists is still served, by `LLM_PROVIDER`, and logs `model_not_listed` — the lists say where a model is
known to live, not which models are allowed, so a model named in `NODE_MODEL_OVERRIDES` need not be listed.
Authentication and bad-request errors are not retried; the next model is tried straight away. Each attempt is
visible in the trace: a failed model's LLM span says why it failed and which model is tried next, and retries are
`retry` events on the span (section 7).

### 5.3 Unique platform

| Setting | Default | Purpose |
|---|---|---|
| `UNIQUE_API_BASE_URL` | | Unique API base, e.g. `https://gateway.<tenant>.unique.app/public/chat` |
| `UNIQUE_API_VERSION` | `2023-12-06` | Unique API version sent by the SDK |
| `UNIQUE_APP_ID`, `UNIQUE_APP_KEY` | | App credentials (SDK, Event Socket) |
| `UNIQUE_COMPANY_ID`, `UNIQUE_USER_ID` | | Identity used when a request carries none (API calls, LLM calls). Webhook turns use the event's own user and company. |
| `UNIQUE_STEPS_ENABLED` | `true` | Show per-step progress (orchestrator, agents, …) in the Unique chat while a turn runs |
| `UNIQUE_STREAM_REPLY` | `true` | Push the reply to the chat in chunks before the final save (typing effect); used for answers Unique did not stream itself |
| `UNIQUE_STREAM_CHUNK_WORDS` | `40` | Words per chunk when `UNIQUE_STREAM_REPLY=true` |
| `UNIQUE_NATIVE_STREAMING` | `true` | Real streaming: Unique streams the final answer live (`Integrated.chat_stream_completion`) when the answer's model is served by Unique, and renders its `[sourceN]` citations from the `searchContext` we send. LLMaaS / fallback models and failed streams keep the replay and our own citation rendering. Note that `NODE_MODEL_OVERRIDES["final_agent"]` decides the model here: pinning that node to a model Unique does not serve turns native streaming off with no error |

### 5.4 Webhook security

| Setting | Default | Purpose |
|---|---|---|
| `UNIQUE_WEBHOOK_VERIFY_SIGNATURE` | `false` | `true`: reject requests without a valid `X-Unique-Signature` (production webhook). Keep `false` for the SSE listener and local tests. |
| `UNIQUE_WEBHOOK_ENDPOINT_SECRET` | | Signing secret from Unique. If verification is on and this is empty, the webhook returns `503 verification_unavailable`. |
| `UNIQUE_WEBHOOK_EXPECTED_MODULE_NAME` | | Only answer external-module events of this module name; empty = any |

### 5.5 SSE listener (local development)

| Setting | Default | Purpose |
|---|---|---|
| `SSE_ENABLED` | `false` | Start the built-in Event Socket listener with the app (section 3.1) |
| `SSE_URL` | | Event Socket stream URL: `https://gateway.<tenant>.unique.app/public/event-socket/events/stream` |
| `SSE_SUBSCRIPTIONS` | `unique.chat.external-module.chosen` | Comma-separated events to subscribe to (add `unique.chat.user-message.created` to answer every message in the space) |
| `SSE_WEBHOOK_URL` | `http://127.0.0.1:8000/relationship-manager/webhook` | Where events are forwarded; must match this app's port |
| `SSE_ASSISTANT_ID` | | Only forward events of this assistant (space); empty = all |
| `SSE_MAX_CONCURRENT` | `10` | Events forwarded at the same time; up to 5× this many may wait, more are dropped and logged |

### 5.6 Conversation history

Every history line carries when it was sent, as `[2026-11-14 09:12 UTC, 2 days ago] User: ...` (the Unique
`createdAt` of the message; the in-process fallback history stamps the turn itself). The summary of the older turns
keeps those dates, and the orchestrator prompts say how to weigh them: the newest match wins for a reference such as
"that account", and figures quoted days ago are re-fetched rather than reused.

| Setting | Default | Purpose |
|---|---|---|
| `UNIQUE_HISTORY_ENABLED` | `true` | Webhook turns: read earlier messages of the Unique chat as context |
| `HISTORY_RAW_TURNS` | `3` | Most recent turns passed verbatim |
| `HISTORY_SUMMARY_MAX_TURNS` | `20` | No longer used (the summary is rolling, see below) |
| `HISTORY_SUMMARY_TIMEOUT_SECONDS` | `30.0` | If the summary takes longer, the turn continues without updating it |
| `HISTORY_SUMMARY_MAX_WORDS` | `300` | Length the rolling summary is kept under (no minimum; e.g. `200`) |
| `HISTORY_FETCH_TIMEOUT_SECONDS` | `20.0` | Limit for each of: reading Unique, reading and writing the stored summary |
| `POSTGRES_ENABLED` | `false` | Needed for the stored summary; without it only the latest turns are passed |

**Rolling summary.** With `n = HISTORY_RAW_TURNS`, the Unique turns and the stored summary (table
`chat_history_summary`: chat, assistant, user id/name, `correlation_id` of the turn that last wrote it, `summarized_turns`, `summary`, `updated_at`) are read in
parallel. The summary should cover `((turns - 1) // n) * n` turns, so 1..n turns stay verbatim: 10 turns -> 9
summarised + 1 verbatim; 6 -> 3 + 3. When it covers fewer (every n turns, or after a failed update), one LLM call
folds the missing turns into the previous summary and the row is overwritten, so a failed update is caught up on the
next turn. If Unique, Postgres or the LLM fails, a warning is logged, `step.load_history` is marked failed and the turn
continues with what is left (stale summary + the turns it misses, or no history so the in-process one is used).
| `GRAPH_CHECKPOINTER_ENABLED` | `true` | In-process short-term memory per session (history and a pending clarification question). Used by `/agent/chat`, and by webhook turns when the Unique history is unavailable. |

### 5.7 Agent behaviour

| Setting | Default | Purpose |
|---|---|---|
| `MAX_AGENT_ITERATIONS` | `3` | Reason → tool call → observe rounds per agent. An agent still holding tool calls when the last round is used up gets one extra LLM call to write its summary, so N rounds means up to N+1 LLM calls. A backstop for a loop that misbehaves, not a budget: the number is never put in the agent's prompt, so it stops when the results answer the objective rather than when the rounds run out |
| `AGENT_MAX_REPLAN_LOOPS` | `1` | How often the sufficiency check may send the turn back to the orchestrator to fetch more. Each round is checked, so N re-plans means the check runs up to N+1 times in a turn |
| `AGENT_TOOL_TIMEOUT_SECONDS` | `90.0` | Time limit for one tool call |
| `AGENT_MAX_PARALLEL_TOOL_CALLS` | `8` | Tool calls an agent runs at once |
| `AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE` | `400000` | Characters of one tool result kept as evidence |
| `AGENT_STRUCTURED_OUTPUT_ATTEMPTS` | `2` | Tries to get valid JSON from the LLM (the validation error is sent back each time) |

### 5.8 Admin agent (CLM assistant on Unique)

| Setting | Default | Purpose |
|---|---|---|
| `ADMIN_CLM_ASSISTANT_ID` | (set in code) | Unique assistant the admin agent asks |
| `ADMIN_CLM_CHAT_ID` | | CLM chat reused when `ADMIN_CLM_REUSE_CHAT` is true |
| `ADMIN_CLM_REUSE_CHAT` | `false` | `false`: a new CLM chat per admin query, so earlier questions never shape the answer |
| `ADMIN_CLM_STOP_CONDITION` | `completedAt` | CLM message field awaited; `completedAt` waits until its references are attached |
| `ADMIN_AGENT_MAX_RETRIES` | `1` | Retries of a failed CLM call |
| `ADMIN_ALLOWED_MODELS` (constant, `app/constants.py`) | `("gemma-4-31b-it", "mistral-medium-3-5-0")` | Models the CLM may be asked to answer with, sent as `language_model`. The RM's choice is used when listed, otherwise the first entry. Needs `allowModelSwitching` on the CLM space. Set to `()` to disable |

### 5.9 Tool retries and circuit breaker

| Setting | Default | Purpose |
|---|---|---|
| `TOOL_MAX_RETRIES` | `2` | Retries of a tool call on temporary errors |
| `TOOL_RETRY_BASE_DELAY`, `TOOL_RETRY_MAX_DELAY` | `1.0`, `8.0` | First and maximum retry wait (seconds); also used by the admin agent |
| `TOOL_RETRY_ON_TIMEOUT` | `false` | Also retry timed-out calls (off: with a 90 s timeout a retry could hold the turn for minutes) |
| `CIRCUIT_BREAKER_FAILURE_THRESHOLD` | `5` | After this many failures in a row, a tool server / CLM space is skipped … |
| `CIRCUIT_BREAKER_COOLDOWN_SECONDS` | `60.0` | … for this long, so a broken dependency fails fast instead of slowing every turn |

### 5.10 Large data (map-reduce)

When tool results are too large for the model's context, they are split into chunks, the relevant facts are extracted
from each chunk in parallel, and the results are merged.

The ReAct loop checks both individual and accumulated tool results as soon as a batch returns, before its next
reasoning call or forced summary. Earlier observations and their records are updated together when consolidated.
The later evidence-level check remains in place for results merged across agents.

| Setting | Default | Purpose |
|---|---|---|
| `MAP_REDUCE_ENABLED` | `true` | Turn the consolidation on/off |
| `MAP_REDUCE_CONTEXT_WINDOW_TOKENS` | `128000` | Context window of the model in use |
| `MAP_REDUCE_AGENT_CONTEXT_SHARE` | `0.5` | Share of the window tool results may fill inside one agent run |
| `MAP_REDUCE_TRIGGER_TOKENS` | `40000` | A result or accumulated agent results above this are consolidated before the next reasoning/summary call |
| `MAP_REDUCE_MIN_TOKENS` | `4000` | Results below this are never consolidated |
| `MAP_REDUCE_CHUNK_TOKENS` | `24000` | Chunk size per extraction call |
| `MAP_REDUCE_MAX_PARALLEL` | `4` | Extraction calls at once |
| `MAP_REDUCE_MAX_DEPTH` | `3` | Rounds of merging before giving up |
| `MAP_REDUCE_CHARS_PER_TOKEN` | `3.5` | Characters per token used for the estimates |

### 5.11 Network (client environments)

| Setting | Default | Purpose |
|---|---|---|
| `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` | | Corporate proxy, applied at startup to all outgoing calls |
| `SSL_CA_CERT_PATH` | | CA bundle for an internal certificate authority |
| `SSL_VERIFY` | `true` | `false` disables certificate checks (self-signed endpoints; never in production) |

### 5.12 Database and audit

| Setting | Default | Purpose |
|---|---|---|
| `POSTGRES_ENABLED` | `false` | Use Postgres; `false` skips all database work (`/health` shows `disabled`) |
| `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DATABASE` | `localhost`, `5432`, `postgres`, ``, `rm_agent` | Connection |
| `DB_STARTUP_REQUIRED` | `false` | `true`: refuse to start if the database is unreachable; `false`: start degraded |
| `DB_CONNECT_TIMEOUT_SECONDS` | `3` | Connect timeout |
| `DB_ECHO` | `false` | Log every SQL statement |
| `AUDIT_ENABLED` | `true` | Write the `query_audit` row for each turn; `false` keeps only the `audit` log stream |

The app initialises the database at startup; `python scripts/init_db.py` does the same without starting the server.
If `POSTGRES_DATABASE` does not exist on the server, it is created — `POSTGRES_USER` needs the `CREATEDB` privilege
and access to the `postgres` maintenance database, otherwise the database has to be created by hand. Tables are then
created if missing. Existing tables are left untouched: a column added to a model later must be applied with SQL.

### 5.13 Logging

| Setting | Default | Purpose |
|---|---|---|
| `LOG_FORMAT` | `json` | `json`: one object per line with `correlation_id`, `trace_id`, … (for ELK). `text`: readable, for local work. |
| `ENABLE_FILE_LOGGING` | `true` | Also write log files (console output is always on) |
| `LOG_FILE` | `logs/app.log` | Operational log |
| `AUDIT_LOG_FILE` | `logs/audit.log` | Compliance log: one `query_completed` record per query |
| `LOG_PAYLOAD_MODE` | `short` | `short`: only the first/last characters of prompts, replies and tool results; `full`: everything |
| `LOG_PAYLOAD_EDGE_CHARS` | `200` | Characters kept at each end in `short` mode |

### 5.14 Tracing (Arize Phoenix / Arize AX)

| Setting | Default | Purpose |
|---|---|---|
| `ARIZE_ENABLED` | `true` | Send traces; if the collector or the packages are missing, the app runs without tracing |
| `ARIZE_LOCAL_MODE` | `false` | `true`: local Phoenix at `ARIZE_OTLP_ENDPOINT` (checked for reachability at startup). `false`: deployed collector. |
| `ARIZE_OTLP_ENDPOINT` | `http://127.0.0.1:6006/v1/traces` | Local collector |
| `ARIZE_DEPLOYED_OTLP_ENDPOINT` | | Deployed / enterprise collector |
| `ARIZE_SPACE_ID`, `ARIZE_API_KEY` | | Deployed mode authentication (sent as `space_id` and `api_key` headers) |
| `ARIZE_PROJECT_NAME` | `rm-agent` | Project name in Phoenix / Arize |
| `ARIZE_CAPTURE_MESSAGE_CONTENT` | `full` | How much content spans carry: `full` = prompts and replies on LLM spans, input and output on the query, node, agent and tool spans; `short` = the same, every text trimmed to `ARIZE_CONTENT_EDGE_CHARS` at each end; `partial` = the query span's own input and output only, nothing from the nodes, agents, tools and LLM calls inside it; `off` = no content at all. Metadata, token counts, statuses and error messages are sent in every mode. `true` / `false` still read as `full` / `off`. |
| `ARIZE_CONTENT_EDGE_CHARS` | `200` | Characters kept at each end of every text in `short` mode |
| `ARIZE_LLM_PROVIDER` | | `llm.provider` on LLM spans; must equal the provider in your Arize cost config. Empty = the `LLM_PROVIDER` name. |
| `ARIZE_LANGCHAIN_AUTO_INSTRUMENT` | `false` | LangChain auto-instrumentation; duplicates the app's own spans (LangGraph's run spans appear next to the `node.*` spans), so keep off |
| `ARIZE_TIKTOKEN_ESTIMATE` | `false` | Estimate missing token counts with tiktoken instead of ~4 characters per token (needs the vocabulary cached or downloadable) |

Only the app's own spans are exported: the tracer provider is private, not the global OpenTelemetry one (section 7).

Local trace viewer: `uv sync --extra phoenix`, then `phoenix serve`, set `ARIZE_LOCAL_MODE=true` and open
http://127.0.0.1:6006.

### 5.15 Reserved settings (no effect yet)

These are accepted, so existing env files keep working, but no code reads them yet:
`API_V1_STR`, `MCP_ENABLED` (only triggers a startup warning when `MCP_SERVER_URL` is empty),
`MCP_SERVER_URL`, `MCP_CRM_SERVER_URL`, `MCP_TRANSPORT`, `MCP_TIMEOUT`, `MCP_MAX_TOOL_ITERATIONS`,
`ENTITLEMENTS_ENABLED`, `GUARDRAILS_ENABLED`, `PII_MASKING_ENABLED`, `LTM_ENABLED`, `QDRANT_*`, `EPISODIC_*`.
(The MCP integration does not use these; it is configured with
`MCP_PORTFOLIO_SERVER_IDS` and `MCP_CLIENT_INTERACTION_SERVER_IDS`, see Integrations.)

**Renamed: `PHOENIX_*` is now `ARIZE_*`.** Every tracing setting in section 5.14 was renamed; the old names are
no longer read. Because the settings model ignores unknown keys, a `PHOENIX_*` variable still set in a deployed
environment is silently dropped rather than reported, so rename them there as well or that environment falls back
to the defaults. The Python package and the local viewer keep their own name (`--extra phoenix`, `phoenix serve`).

Settings removed from `.env.example` but still accepted (ignored) so old env files keep working:
`ARIZE_SPACE_ID_HEADER`, `ARIZE_API_KEY_HEADER`, `UNIQUE_AUTH_COMPANY_ID`, `UNIQUE_AUTH_USER_ID`,
`ADMIN_AGENT_TIMEOUT_SECONDS`, `DEFAULT_AGENT_TIMEOUT`, `MEMORY_STORAGE_PATH`, `LONG_TERM_MEMORY_PATH`,
`MEMORY_DATABASE_URL_OVERRIDE`.

---

## 6. Architecture: multi-agent LangGraph workflow

Every RM message runs through one compiled LangGraph (`app/graph/builder.py`). Entry point: `run_turn()` in
`app/graph/runner.py`.

```mermaid
flowchart TD
    S([START]) --> O{orchestrator}
    O -->|greeting| DR[direct_reply] --> E([END])
    O -->|out of scope| SD[safe_decline] --> E
    O -->|needs clarification| AH[ask_human]
    AH -->|the RM answered the card| O
    AH -->|nobody answered| E
    O -->|data request| SDP[stage_dispatch]
    SDP -->|Send per step| PA[portfolio_agent]
    SDP -->|Send| CA[client_interaction_agent]
    SDP -->|Send| AA[admin_agent]
    PA --> SJ[stage_join]
    CA --> SJ
    AA --> SJ
    SJ -->|next stage| SDP
    SJ -->|all stages done| R[reduce_outputs] --> SU{sufficiency_check}
    SJ -->|admin only, answer in hand| AD[admin_direct] --> E
    SU -->|replan, or ask the RM| O
    SU -->|sufficient or partial| F[final_agent] --> E
```

Print the diagram from the compiled graph with `render_graph_mermaid()` in `app/graph/builder.py`.

### Nodes

| Node | Role |
|---|---|
| `orchestrator` | Phase-adaptive LLM decision: intent, entities, execution plan |
| `direct_reply`, `safe_decline` | End the turn with the text the orchestrator wrote (greeting, polite decline) |
| `ask_human` | Puts the question to the RM as a form card and waits inside the turn; back to the orchestrator with the answer. Nobody answering is not a dead end: the card being dismissed, the wait running out, or the node hitting its own limit all carry the turn on with what is already known, so the RM gets an answer over the scope that was settled instead of only the question back |
| `stage_dispatch` / `stage_join` | Run the plan stage by stage; steps in one stage run concurrently (LangGraph `Send`). Bookkeeping only, so they have no span in the trace. |
| `portfolio_agent`, `client_interaction_agent` | ReAct agents: reason, call tools in parallel, observe, repeat (bounded) |
| `admin_agent` | Asks the CLM assistant on Unique. Its answer is tidied where it arrives (`app/tools/admin_client.py`), so the padding, trailing spaces and repeated `---` rules it writes are gone before the answer is delivered or read as evidence — the same clean-up the final answer gets |
| `reduce_outputs` | Renders tool output as evidence text, consolidates oversized outputs and numbers the sources |
| `sufficiency_check` | One LLM judge: coverage, grounding, re-fetch instructions or a question for the RM. It is shown what each agent is for and which tools the agents that ran could call (`<agent_capabilities>`), so it can tell an agent that skipped a tool it had, which another round can fix, from data no agent has a tool for, which is a gap to report |
| `final_agent` | Writes the structured markdown answer; only the sources it cites are returned |
| `admin_direct` | Delivers the administrative agent's own answer as the turn's answer, with its sources numbered the usual way. No LLM call. Taken only when `ADMIN_DIRECT_ANSWER` is on, the plan was that agent alone, and its call returned an answer (`app/graph/direct_answer.py`); anything else keeps the route above |

### Request flow

1. The API receives the RM query (`/agent/chat`, `/agent/stream`) or a Unique webhook event. The webhook
   acknowledges at once and answers in the background.
2. Middleware attaches the correlation id (`X-Correlation-ID`). The turn opens its root span `query` (section 7),
   which covers the whole turn, including the history load and the reply delivery of webhook turns.
3. `run_turn` restores the conversation history and runs the graph.
4. The orchestrator replies directly, asks the RM a question, or produces an execution plan.
5. Agents run the plan stage by stage (parallel inside a stage). One stage with one step is single, one stage with
   several steps is parallel, several stages are sequential (a later agent receives earlier findings).
6. Outputs are reduced to evidence text with numbered sources.
7. The sufficiency check approves, loops back to the orchestrator (replan, or a question for the RM), or accepts gaps.
8. The final agent writes the markdown answer; cited sources and evaluations are returned with it.

### Orchestrator phases

One decision schema, a different prompt per phase (`app/prompts/orchestrator/`); the phase is derived from the state
(`app/agents/orchestrator/phase.py`).

| Phase | When | Prompt |
|---|---|---|
| `routing` | Fresh RM message | `routing.py` |
| `clarification_followup` | The RM is answering a question — on the card raised earlier in this turn, or in their next message when the turn had ended on it | `clarification_followup.py` |
| `replan` | Sufficiency asked for a re-fetch | `replan.py` |
| `human_in_the_loop` | Sufficiency needs input only the RM has | `human_in_the_loop.py` |

Each orchestrator visit runs exactly one phase. Its LLM call is traced as `llm.orchestrator.decision` in every phase;
the phase is the `app.decision.phase` attribute of the `node.orchestrator` span.

### Asking the RM mid-turn

When the turn needs something only the RM can give, it asks them there and then: a form card appears in the chat
(Unique's Elicitation API), the turn waits, and it carries on with the answer. The question still becomes the reply
and the turn still ends when nobody answers — that is the fallback, not the normal path.

Three places ask, all through the one entry point `ask(HitlRequest)` in `app/services/hitl.py`:

| Where | What it asks about |
|---|---|
| `ask_human` node | Anything the orchestrator or the sufficiency check marked `needs_clarification` |
| `app/graph/nodes/orchestrator_node.py` | A client email address that is missing, or collides with a stored one. The collision card offers the addresses to choose between and no free-text box: nothing read the text an RM typed there, so the box could only lose what they wrote. An RM who means a third address dismisses the card and says so in a message, which is read normally |
| `app/services/access_review.py` | Accounts a data source returned but refused, or refused outright |

How it behaves:

- **Two waits.** A question answered by picking an option waits `HITL_OPTIONS_TIMEOUT_SECONDS` (2 min); one with a
  free-text box waits `HITL_TEXT_TIMEOUT_SECONDS` (3 min). Both in `app/constants.py`.
- **A default when there is one.** `clarification.default_option` is used if nobody answers, and the chat says so.
  Without a safe default the turn carries on with the portfolios it already has and the answer states what it could
  not cover; with nothing at all to go on, the question becomes the reply.
- **Bounded.** At most `HITL_MAX_ROUNDS_PER_TURN` questions and `HITL_MAX_TOTAL_WAIT_SECONDS` of waiting per turn,
  kept well under `RUN_STALE_AFTER_SECONDS` so a waiting turn is never mistaken for a dead one.
- **Waiting is not work.** `excuse_wait()` in `app/utils/timeouts.py` pushes the turn's and the node's deadlines out
  by exactly the time spent waiting, so a pause never causes a timeout. The traces keep this honest: `app.hitl.wait_ms`
  on the node span, `app.hitl.count` and `app.turn.compute_ms` (wall clock minus every wait) on the `query` span.
  Read `app.turn.compute_ms`, not `latency_ms`, when you want the turn's own time.
- **Stop still works.** The wait polls the Stop flag between reads, so the RM does not have to wait out the timer.
- **Every answer is kept**, in `state["hitl_records"]`, and rendered into the orchestrator, agent, sufficiency and
  final-answer prompts, so nothing asks twice and the answer can say what was assumed.

The card only renders while the assistant message has a step running (Unique ticket UN-19815), which is why `ask()`
opens one first. With no chat to ask in — `/agent/chat` and `/agent/stream` — it is skipped and the old
question-as-the-reply behaviour applies. Set `HITL_ENABLED = False` in `app/constants.py` to go back to that
everywhere.

### LLM-written text, no canned rules

Greetings, declines, clarification questions, re-fetch instructions and explanations of missing data are written by
the LLM. Output is validated by Pydantic schemas; an invalid answer is sent back with the validation error
(`AGENT_STRUCTURED_OUTPUT_ATTEMPTS`). If the LLM stays unavailable the turn fails with an error instead of a canned
answer. The only deterministic controls are safety limits: replan cap, ReAct iteration cap, tool timeouts, and removal
of citation markers the model invented.

**Spacing** is normalised by one function, `tidy_markdown` (`app/utils/markdown.py`): blank-line padding is
collapsed, trailing spaces and repeated horizontal rules are dropped, and the gap a removed marker left is
closed. It is whitespace only — the words and every markdown construct stay as written, list indentation
included, and a `---` directly under text is left alone because that is a heading underline, not a separator.
The prompt also tells the model not to use horizontal rules or decorative spacing, so the clean-up is a safety
net rather than the fix.

It is applied at three points, which is everything a reader sees:

| Where | Why |
|---|---|
| the final answer (`strip_unknown_markers`) | what the RM reads |
| terminal replies (`app/graph/nodes/terminal_nodes.py`) | greetings, declines and clarification questions take a different path and would otherwise be untidied |
| evidence (`strip_source_ref_tokens`) | the sufficiency check and the final agent read it; a procedure flattened here is reproduced flattened in the answer |

Deliberately **not** applied where text is meant to become one line: the results overview
(`format_results_overview`), the handoff context (`build_handoff_context`) and chat history (`_clean`) each
join on whitespace on purpose, because they are compact one-line summaries, not content to reproduce.

### Scoping with request metadata

The orchestrator extracts the client, portfolio ids, time range and topics from the message. Portfolio ids are taken
only from what the RM typed (the latest message, or earlier messages it refers back to). `client_id` falls back to the
request metadata when the message names no client. If a mandatory detail is missing (e.g. portfolio data is needed but
no id was typed), the RM is asked. Agents call tools once per portfolio id in scope.

Request metadata:
- `client_id`: selected customer (webhook: `payload.configuration.customerId`).
- `active_portfolios`: list of `{"id": ...}`; accepted, but not used to scope portfolio queries.
- `tool_outputs` (request field): accepted for compatibility, ignored.

### Progress steps the RM sees

While a turn runs, each node writes a MessageLog entry to the chat (`UNIQUE_STEPS_ENABLED`). A step opens with
what is being done and, when the node finishes, is replaced by what it found. All wording is RM-facing: business
language only, never a tool name, agent id, node name or internal check, and effort is shown as counts so a long
wait has a visible reason.

| Step | Opens with | Closes with (examples) |
|---|---|---|
| orchestrator | Reading your question and deciding what to do | `Understood your question, I'll look into portfolio data, in 2 steps` · `Answered you directly, nothing to look up for this one` |
| stage dispatch | `Step 1 of 2: bringing in portfolio data` (one per stage; omitted when there is no plan) | same text, marked done |
| each agent | `Portfolio Insights Agent: looking up portfolio data` | `data retrieved in 3 lookups (~46K tokens, 12 sources)` |
| reduce outputs | Going through everything that came back | `Went through ~86K tokens of information` · `Synthesised ~900K tokens of information into ~57K tokens to work from` |
| sufficiency | Checking the answer covers your question | `All checks passed, your question is fully covered` · `Something was still missing, going back to fetch it (1 detail)` |
| final | Writing your response | `Your response is ready, backed by 6 references` |

Where the wording lives: fixed opening labels in `STEP_LABELS` (`app/constants.py`), the shared vocabulary and
size helpers in `app/graph/step_text.py`, and the closing text in the `describe_*` function next to each node.
A node whose step text depends on the state passes `label=` to `traced_node` (only the stage announcement does).
Token figures are estimates from `estimate_tokens`, the same sizer map-reduce uses.

ReAct agents also open an analysis step with the raw result size immediately after retrieval, before access review,
consolidation or further reasoning. It closes when the agent finishes analysing the information, or as failed when
analysis fails. Later retrieval batches announce their additional raw volume separately. The agent's own closing
step reports the same raw size (`retrieved_tokens`), not the size left after map-reduce.

### Progress bar

Alongside the steps, a turn drives the percentage bar on the assistant message via Unique's `MessageExecution`
API (`app/services/unique_progress.py`), controlled by `UNIQUE_PROGRESS_ENABLED`. Both the config field and a
plain environment variable of that name are honoured, so a container needs no code change. The API accepts only
`type=DEEP_RESEARCH`, so switching the bar on tells Unique this message is a deep-research execution; how the UI
renders that is the frontend's call and is not documented.

**What the RM sees, and why closing the bar matters.** The chat shows the steps live and reads the execution
record when a message is loaded, so the bar typically appears on a page reload rather than during the turn, and
what it shows is whatever was last written to that record. A bar left part-way stays part-way for good. Every
path that ends a turn therefore closes it: the answered turn, the salvaged answer, the stopped/timed-out/failed
replies, a backstop in the webhook's `finally` for a background task cancelled outright, and
`ProgressReporter.adopted` for a turn another process finishes after a crash (`app/services/recovery.py`).

How the percentage is derived, since a turn has no fixed length:

- Each node carries a **relative weight** (`app/graph/progress.py`): orchestrator 1, each agent 5, reduce 2,
  sufficiency 1, final 3. Only the ratios matter; nodes that just do bookkeeping weigh 0.
- The turn starts on a **provisional total** of 12 — the smallest turn that actually looks something up
  (`1 + 5 + 2 + 1 + 3`). It is deliberately not "the orchestrator alone": that would be exact and useless, since
  `done` would equal `total` the moment the orchestrator finished and the bar would read 99% — and stay there,
  because the percentage is a high-water mark. A turn that stops to ask the RM a question used to do exactly
  that, and sat at 99% for the whole of the real work that followed.
- **Every orchestrator pass re-sizes the turn** under one rule: the total becomes what the turn has already
  spent plus `turn_total(plan)` — this decision, the round it plans, and the answer. The same rule covers the
  first decision, a re-plan and the pass that follows an answer from the RM, so the total is exact at each point
  rather than an estimate that drifts. A terminal turn (greeting, decline, a question back) has no plan and
  leaves the provisional total alone.
- The total only ever grows and the percentage is a **high-water mark capped at 99** until the turn ends, so a
  round added mid-turn holds the bar steady instead of dropping it — the title changes ("Working out what is
  still missing", "Waiting for your answer") to show it is still alive. A loop-back therefore means the earlier
  readings were overstatements; that is inherent, since nothing knows a second round is coming until the check
  asks for one.
- The bar is updated **when a node starts and again when it finishes**. The start carries the title of what is
  running; the finish carries the new percentage, because that is the moment it changes and the node that
  follows is often one that does not report — a stage boundary, or a sibling agent in the same stage that is
  still running. A call is skipped when neither the percentage nor the title moved.
- `secondsRemaining` is extrapolated from work done, so the **time spent waiting on the RM is subtracted**
  (`HitlBudget.waited_seconds`); otherwise every estimate after a question is inflated by however long they took.

A two-agent turn reads 0 → 5 → 35 → 64 → 76 → 82 → 99 → 100, the 35 being the first of the two agents finishing
while the other still runs. A turn that opens with a clarification waits at 8% while the card is up, then climbs
from there once the RM answers.

### Request context: now, and who is in scope

`format_metadata_block` (`app/agents/formatting.py`) renders the request context every prompt sees, and always opens
with the current date and time in UTC (`app/utils/datetime_utils.py`), followed by `client_id` when one is selected.
The orchestrator's copy also carries the RM's `rm_first_name` (`include_rm_name=True`), used only to greet them.
That block reaches the orchestrator (all four phases), both ReAct agents, the sufficiency check and the final agent,
so a relative period ("last 30 days", "this quarter", "YTD") is resolved against a real date instead of guessed. The
portfolio / account ids in scope travel with it: `known_entities` for the orchestrator, sufficiency check and final
agent, the `<scope>` block for the ReAct agents.

Portfolio ids are extracted by the orchestrator (`PORTFOLIO_ID_EXTRACTION_RULES`, `app/prompts/common.py`) in three
ordered steps, stopping at the first that yields any: the RM's latest message, then the newest earlier RM message
that names ids, then — only when neither does and the RM points back at what was shown them ("those", "the second
one") — **the newest Assistant answer in the history that names ids**. That third step reads one answer only and
never merges it with another turn's set, so a reference to "those accounts" resolves instead of forcing a
clarification. A latest message that moves to a different client or account carries nothing over, at every step.

Recent conversation takes priority over the older summary's `Identifiers` section. That section is historical
memory, not active portfolio scope; summary entries retain their dated speaker and portfolio set rather than
merging IDs from different turns into one inventory.

When a portfolio tool's schema supports a list of IDs, the prompt requests one call with all in-scope IDs.
Separate calls are reserved for single-ID schemas, explicitly requested individual calls, or distinct constraints
that cannot share one call. Per-portfolio reporting and comparisons still use batched retrieval.

### Telling the RM what was searched when nothing was found

A tool call that succeeds but returns nothing is an answer, not a failure (`ToolCallRecord.no_data`), and the two
are kept apart the whole way down:

- The ReAct agents must state the scope behind every result, and put an empty one on the `Not found:` line with its
  ids and its exact period as dates — a bare "no data" is rejected by the prompt (`app/prompts/react.py`).
- `format_empty_lookups` (`app/agents/formatting.py`) renders those calls with their arguments verbatim, so the
  dates actually sent survive into the prompts. It sits beside `format_retrieval_issues`, never inside it.
- The sufficiency check reads it as `<lookups_with_no_data>`: never a reason to replan (the one exception is a
  lookup that searched the wrong ids or period, which is a misread request), and the scope goes into the data gap.
- The final agent reads the same block and must name what was searched — which ids, which period as real dates —
  *before* saying nothing was found, and must never word it as a failure or a retry. Where a line carries no date
  argument, it says the search was not bounded by a date rather than inventing one.

Alongside it, the final agent must attribute every figure to a named portfolio or account id, copied exactly: in
the section heading, the first column of a table, or the sentence itself, so the RM never has to work out which
account a number came from.

### Project layout

```text
main.py                entry point (command-line options, uvicorn)
app/
  main.py              FastAPI app factory, startup/shutdown, SSE listener start
  config.py            all settings (section 5)
  constants.py         names, labels and fixed limits
  routes/              FastAPI routers (agent, llm, webhook)
  graph/               state, builder, edges, tasks, nodes/, runner, step_text (step wording), progress (node weights)
  agents/              orchestrator/, react_agent, admin_agent, sufficiency, final_agent, formatting
  prompts/             one file per use case; orchestrator/ has one file per phase
  schemas/             Pydantic contracts
  tools/               integrations (placeholders) and the registry that selects them
  services/            LLM routing, Unique chat/webhook/SSE, history, citations, evaluation, audit
  components/          reusable, project-independent code
  utils/               logger, datetime_utils, humanize (counts/sizes), progress (weighted %), markdown (tidying)
  observability/       portable tracing/logging package
scripts/               SSE forwarder, DB init, project-structure generator
tests/                 pytest suite
```

### Reusable components (`app/components/`)

Depend only on `langchain-core` and `pydantic`, so they can be copied into another project.

| Component | Use |
|---|---|
| `structured_output.py` | `invoke_structured(llm, messages, Schema, post_validate=...)`: JSON answer, validation, repair retries |
| `react/` | `ReActRunner(llm, tools, system_prompt=..., config=ReActConfig(...))`: bounded tool-calling loop with parallel calls, timeouts, duplicate-call protection |
| `messages.py` | `extract_text` for model message content |

### Integrations

The portfolio and client-interaction agents use **MCP tools**, consumed the Unique way: the space owns the MCP
servers and the user's login to them, and our external module only consumes what Unique sends.

- **Which tools exist:** the space admin enables the AAA, Outlook and Fano connectors (and their tools) for the
  space. Unique sends the resolved servers on every `unique.chat.external-module.chosen` event as
  `payload.mcpServers`; tool names arrive namespaced (`outlook_search_emails`). `isConnected` is never used to drop
  a tool (it is not a login check).
- **Where they go:** the webhook keeps them in the graph state (`mcp_servers`), so every checkpoint carries them
  and a resumed run uses the same tools; `build_stage_tasks` hands them to each agent on `AgentTask.mcp_servers`.
- **Which agent gets what:** configuration only. `MCP_PORTFOLIO_SERVER_IDS` and
  `MCP_CLIENT_INTERACTION_SERVER_IDS` (`app/config.py` or the environment) list, comma-separated, the Unique MCP
  server ids each agent may use. Only those servers are used, and **every** tool they send goes to the agent:
  tools are added dynamically, nothing is listed per tool. The defaults are placeholder ids to be replaced.
- **Arguments:** no schema validation or transformation on our side. The model sees each tool's own input
  schema and description, and its arguments are sent unchanged (the account / portfolio id comes from the agent;
  other parameters have server defaults and are passed only when needed). When the server rejects a call
  (wrong value or type, missing parameter, `isError` result) it is logged as a warning and the agent gets the
  server's message plus the tool's expected arguments, so it can correct the call.
- **Correlation id:** the one argument the app fills itself. A tool whose input schema declares a correlation id
  is always called with **this turn's** id, whatever the model wrote for it, so one flow stays traceable from the
  webhook through to the MCP server. The spellings that count as one are listed in `MCP_CORRELATION_ID_ARGUMENTS`
  (`app/constants.py`) and matched ignoring case and separators, so `correlationId`, `correlation_id` and
  `Correlation-ID` are the same argument; add a spelling there when a server uses another one. The argument stays
  in the schema the model sees, so a server that marks it required never gets a call without it; when no
  correlation id is bound for the run (outside a turn) the call goes out as the model wrote it. It is kept out of
  the call's citation, where it would read as noise to the RM.
- **Descriptions and instructions:** the server's own `systemPrompt` and its tools' `systemPrompt` /
  `toolFormatInformation` form a `<tool_guidance>` block appended to the agent's system prompt.
- **Calls and results:** `unique_sdk.MCP.call_tool_async` as the turn's user, in the turn's chat and assistant
  message. Results become `ToolOutput`s: one source per record when the tool carries Unique's
  `referenceMapping`, else one source per call. A record with a real link (an Outlook email's `webLink`) puts it
  on its source; the others (AAA, Fano) are static content citations.
- **No connector:** when none of an agent's servers came with the event, its id list is empty, or a call is
  refused for a missing / expired login, the agent records an `auth_required` failure (never retried, never trips
  the breaker). The step, the sufficiency check and the final answer tell the RM that no connector was found (or
  which one is not connected) and to enable it with the Connect button above the message box.

**One reference per document.** A knowledge source answers with one `SourceItem` per cited *passage*, so the same
document arrives several times under different `source_id`s. `document_key` (`app/services/citations.py`) gives
those chunks one identity, so they share a single `[sourceN]` marker and the RM is not shown the same document
twice. Chunks merge only when they carry **both the same title and the same uri**; a source without a uri keeps
its `source_id` as its identity. Two sources that differ in either field stay separate.

This means a tool's `title` and `uri` are what the RM sees in the reference list. A tool that returns the same
generic title for different records (for example "Portfolio Summary" for every portfolio) with no uri produces
entries that look alike but are genuinely distinct; give such sources a distinguishing title.

### Adding another agent

1. Add its id, display name and capability to `app/constants.py` (`AGENT_*`, `AGENT_TO_NODE`, `AGENT_ORDER`) and to
   `AgentId` in `app/schemas/orchestrator.py`.
2. Create the agent (`ReActAgent(agent_id, system_prompt, tool_provider)` or a class with `run(task)`) and its prompt
   file, then register it in `app/graph/dependencies.py` and `app/graph/builder.py`.

---

## 7. Observability

Built on the portable package `app/observability/`; the app's wiring is `app/services/observability.py`.

One query = one trace, and one correlation id ties its spans, metric attributes and log lines together. The tracer
provider is private (not the global OpenTelemetry one), so only these spans reach Arize AX: HTTP requests and
framework auto-instrumentation are not exported.

| Span | Kind | Created by |
|---|---|---|
| `query` (root: always a new trace, covers the whole turn) | CHAIN | the webhook turn, `/agent/chat`, `/agent/stream` |
| `step.<name>` | CHAIN | steps outside the graph: `load_history`, `map_reduce_tool_output`, `map_reduce_agent_output`, `map_reduce_evidence` |
| `node.<graph_node>` | CHAIN | graph nodes that do work (not `stage_dispatch`, `stage_join` or the agent nodes) |
| `agent.<agent>` | AGENT | ReAct agents and the admin agent (the agent's node) |
| `tool.<tool>` | TOOL | every tool call and the CLM call |
| `llm.<caller>` (e.g. `llm.orchestrator.decision`) | LLM | the LLM router, once per call |

- Every span carries `app.correlation_id`, `session.id` (Arize Sessions view) and `user.id`. A span that ends
  without a failure has the OK status; a failed one has the ERROR status.
- The `query` root carries the token totals of the whole query over all its LLM calls: `app.query.llm_call_count`
  and `app.query.token_count.prompt` / `.completion` / `.total` (`.estimated` is true when a provider reported no
  usage and counts were estimated). Reply delivery of webhook turns is part of the root; it shows
  `app.reply.delivery_ms`. On webhook turns the root's output is always the reply the RM saw, also for a turn that
  was stopped, timed out or failed (the Arize AX Sessions view and session evals read each turn from it); the
  failure itself is the span's status and exception event.
- The root, node, agent and tool spans carry input and output, and the OpenInference `graph.node.id` /
  `graph.node.parent_id` (and `agent.name` on agents) that the Arize AX agent graph is built from. Every span is its
  own graph node: `graph.node.name` is the plain name and `graph.node.id` is that name the first time in a query,
  then `name#2`, `name#3` (parallel calls of one tool, an agent re-run on a replan), so Arize never merges them into
  one node with their latencies added up (group dashboards by `graph.node.name`, not `graph.node.id`, to keep one
  row per node). `app.graph.step` numbers them in start order, and `app.graph.stage` shows
  which agents ran in parallel. A node's output is indented JSON (`output.mime_type` `application/json`), which
  reads as a structure rather than the YAML-like block it used to be; agent outputs stay indented text, so long
  texts keep their line breaks. An agent's input also shows the extra instruction of a repeated (re-fetch) attempt.
- Latency is never added up across parallel work. Every span's own duration is its wall-clock time, so the root
  is the turn, an agent span is that agent's run, and parallel agents or tool calls overlap instead of stacking.
  Tool spans carry the call's own latency (`app.tool.latency_ms`, retries included, waiting for a free parallel slot
  excluded) and `app.tool.step`, the agent step it ran in (calls with the same step ran in parallel). Agent spans
  carry `app.agent.tool_latency_ms`, the wall-clock time the agent spent waiting on tool calls: three parallel 20 s
  calls count 20 s, not 60 s. The Arize AX Timeline tab shows parallel calls as overlapping bars.
- Tool spans carry the keys the Arize AX tool view reads: `tool.name`, `tool.description`, `tool.json_schema` (the
  tool in the OpenAI tool format), `tool.id` (the model's tool-call id, which links the span to the LLM call that
  asked for it) and the arguments as `tool.parameters` and `input.value` (`input.mime_type` `application/json`).
  The schema is recorded in every content mode; the arguments as `ARIZE_CAPTURE_MESSAGE_CONTENT` allows.
- LLM spans carry model (`llm.model_name`, which Arize AX prices), provider (`llm.provider`), `llm.system`, the
  tools offered to the model (`llm.tools`, read by the tool-calling and trajectory evals), input/output messages
  with tool calls, `input.value` = the call's task (the first user message, which Arize AX evals read as the
  question; later user messages are follow-up instructions and an agent step ends with a tool result),
  `llm.finish_reason` when the provider reports it (OpenAI-compatible, and Unique when its reply carries
  `finish_reason` / `finishReason`; never guessed), and token counts (estimated, flagged with
  `app.token_count.estimated`, when the provider returns none). Token totals on the root and map-reduce spans use
  `app.*` keys on purpose: Arize AX prices only LLM spans and would count `llm.token_count.*` on a parent twice.
- Native streaming is reported by two attributes that answer different questions. `app.llm.native_stream` on the
  LLM span says the stream produced a usable answer: it is set false both when the call raises and when Unique
  returns without any text, because the normal call writes the answer in either case. `app.reply.native_stream`
  on the root span says that answer was the one delivered, so a stream our citation checks rejected shows true
  on the LLM span and false on the root. While the integration is being settled on the tenant, five
  `[UNIQUE] native_stream_*` / `[FINAL] native_stream_*` log lines record what we sent, what came back and how
  the `[sourceN]` markers resolved (`app/services/unique_streaming.py`); they carry field names only, never
  content, and can be removed once the platform's return shape and marker mapping are confirmed.
- Outputs that are JSON (a tool result, a structured LLM reply) have `output.mime_type` `application/json`.
- A span holds up to 1024 attributes (`max_span_attributes`; the OpenTelemetry default is 128). Past the limit
  OpenTelemetry silently drops the oldest ones, such as `session.id`, the span kind and the model name, and a long
  agent run's LLM span (one attribute per message and tool call) can pass 128. An `OTEL_SPAN_ATTRIBUTE_COUNT_LIMIT`
  set in the environment wins.
- Retries: every failed attempt that is retried is a `retry` event with its reason (error type, message, HTTP status
  when known): on the LLM span, on the tool span (tool calls and the CLM call), and on `node.orchestrator` /
  `node.sufficiency_check` when an LLM reply was rejected and asked again.
- Map-reduce: one step span per reduction, at agent level (`step.map_reduce_tool_output`, a large tool result or a
  filling context; `step.map_reduce_agent_output`, an agent's results together over the trigger; both run before the
  agent's next reasoning step) and
  at synthesis level (`step.map_reduce_evidence`, an agent's evidence block), traced as one activity however many
  LLM calls it takes. Its input is the original content, its prompt is the goal and context it consolidates for
  (`app.map_reduce.goal` / `.context`) and its output is the final consolidated text, all as the content mode allows
  (a step inside the query: nothing in `off` or `partial`, trimmed in `short`). Its internal LLM calls are
  content-free LLM spans under the step (model, provider, token counts and
  latency; no prompt or reply), so Arize AX prices them with the rest of the query. The step shows the calls made
  (`app.map_reduce.llm_call_count`), the content size in and out (`app.map_reduce.input_tokens` /
  `output_tokens`), the tokens those calls consumed (`app.map_reduce.token_count.*`) and the reasons of failed
  calls. Failed parts mark the step failed.
- Custom metrics: the Arize AX queries are in `app/observability/context.py`, written in Arize AQL (dotted columns
  in double quotes, `FILTER (WHERE ...)`, no `IN` or `COALESCE`).
- Failures: the span is marked failed with "where: what" as status, an exception event, `error.type`,
  `app.error.kind` / `app.error.where` and the HTTP status/body of SDK errors. Handled fallbacks (orchestrator safe
  default, unverified sufficiency check, fallback final answer, history fallbacks) mark their span failed too; the
  `query` root fails only when the turn itself failed (a degraded answer shows `app.query.outcome=degraded`).
- Decisions and signals: `app.decision.*` (phase, intent, agents, execution mode, sufficiency verdict, replans) and,
  on the `query` span, `app.query.*` (outcome, partial answer, tool calls, failures, retries) and `app.quality.*`
  (citation count and coverage, out of scope).
- Correlation id: an incoming `X-Correlation-ID` header is kept (max 128 characters), otherwise a UUID is generated.
  It is returned on every response and written on every span and log line next to `trace_id`.

Logs (`LOG_FORMAT=json`) have a `log_stream` field: `operational` (`LOG_FILE`) and `audit` (`AUDIT_LOG_FILE`). Ship
both with Filebeat/Logstash and route on `log_stream` to separate ELK indices with their own retention; restrict the
audit index to the compliance role.

Enterprise Arize AX: `ARIZE_ENABLED=true`, `ARIZE_LOCAL_MODE=false`, `ARIZE_DEPLOYED_OTLP_ENDPOINT`,
`ARIZE_SPACE_ID`, `ARIZE_API_KEY`. Then call `/agent/chat` or trigger the webhook and check for nested spans
(query → nodes → agents → tools / LLM). Keep `ARIZE_LANGCHAIN_AUTO_INSTRUMENT=false`: when on, LangGraph's own
run spans appear next to the app's node spans.

---

## 8. Testing

```powershell
uv run pytest
# or, inside the activated venv
python -m pytest
```

Graph tests use a scripted LLM (`tests/fakes.py`) keyed by prompt phrases, so every phase and loop is tested without a
model.

---

## 9. Troubleshooting

| Symptom | Check |
|---|---|
| `settings_incomplete` at startup | The listed settings are empty in the env file in use. Is the right file loaded (`--env-file`)? |
| `Unsupported LLM_PROVIDER` | Use `unique_ai` or `openai` |
| Every turn fails, `all_models_failed` in the log | Model name valid? (`GET /agent/llm/models`, then `POST /agent/llm/query`), credentials, proxy/certificates (`SSL_CA_CERT_PATH`, `HTTPS_PROXY`) |
| Nothing happens when chatting in Unique | `SSE_ENABLED=true` and `SSE_URL` set? `[SSE] connected` in the log? `SSE_ASSISTANT_ID` / `UNIQUE_WEBHOOK_EXPECTED_MODULE_NAME` filtering the event out? (section 3.1 table) |
| `[SSE] forward_failed` / connection refused | `SSE_WEBHOOK_URL` port differs from the app's port |
| Webhook returns `400 invalid_signature` | Forwarded/local events are unsigned: set `UNIQUE_WEBHOOK_VERIFY_SIGNATURE=false` |
| Webhook returns `503 verification_unavailable` | Verification on but `UNIQUE_WEBHOOK_ENDPOINT_SECRET` empty |
| Same question answered twice | Built-in listener and forwarder script both running, or several workers with `SSE_ENABLED=true` |
| `phoenix_local_collector_unreachable` | `ARIZE_LOCAL_MODE=true` but no local Phoenix running; start `phoenix serve` or set `ARIZE_ENABLED=false` |
| `uv run` fails with "Access is denied" removing dist-info | OneDrive file lock: close running Python processes and retry, or run `.venv\Scripts\python.exe main.py` |
| No DB should be used | `POSTGRES_ENABLED=false` |

---

## 10. Create a project structure (PowerShell)

`scripts/create_project_structure.ps1` scaffolds the same folder layout for a new project:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\create_project_structure.ps1 -ProjectRoot "my-new-project"
# overwrite existing files
powershell -ExecutionPolicy Bypass -File .\scripts\create_project_structure.ps1 -ProjectRoot "my-new-project" -Force
```

If script execution is blocked, run once in that terminal: `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.
