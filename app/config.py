import os
from pathlib import Path
from typing import ClassVar, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.constants import LLM_PROVIDER_OPENAI, LLM_PROVIDER_UNIQUE, LOG_PAYLOAD_MODE_FULL, LOG_PAYLOAD_MODE_SHORT


_DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
ENV_FILE = os.getenv("APP_ENV_FILE", str(_DEFAULT_ENV_FILE))


class Settings(BaseSettings):
    """Environment-driven application settings. Fields follow the order of
    .env.example; see that file for all keys."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    # LLM provider: unique_ai | openai (openai = OpenAI or any OpenAI-compatible on-prem LLM service)
    LLM_PROVIDER: str = LLM_PROVIDER_UNIQUE

    # Unique AI (required when LLM_PROVIDER=unique_ai)
    UNIQUE_API_BASE_URL: str = "https://api.genix.dev.echonet/public/chat"
    UNIQUE_MODEL_NAME: str = "mistral-medium-3-5-0"
    UNIQUE_APP_ID: str = ""
    UNIQUE_APP_KEY: str = ""
    UNIQUE_API_VERSION: str = "2023-12-06"
    ADMIN_CLM_ASSISTANT_ID: str = "assistant_zy708h5r71qr4k50miwduxuy"

    # LLM-as-a-service (LLMaaS) endpoint exposing the OpenAI API; the client provides the key.
    LLMAAS_BASE_URL: str = ""
    LLMAAS_API_KEY: str = ""
    LLMAAS_MODEL: str = "nemotron-3-super-120b"

    # --- Local setup only (optional) ---

    UNIQUE_COMPANY_ID: str = ""
    UNIQUE_USER_ID: str = ""

    # Proxy
    HTTP_PROXY: str = ""
    HTTPS_PROXY: str = ""
    NO_PROXY: str = ""

    # SSL
    SSL_CA_CERT_PATH: str = ""
    SSL_VERIFY: bool = False

    # Unique Event Socket (SSE) listener -> forwards events to the local webhook
    SSE_ENABLED: bool = False
    SSE_WEBHOOK_URL: str = "http://127.0.0.1:8000/relationship-manager/webhook"
    SSE_URL: str = "https://api.genix.dev.echonet/public/event-socket/events/stream"
    SSE_SUBSCRIPTIONS: str = "unique.chat.external-module.chosen"  # comma-separated
    SSE_ASSISTANT_ID: str = ""  # blank: accept events for any assistant
    SSE_MAX_CONCURRENT: int = 10

    # Server bind
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # --- End of local setup ---

    # Webhook security; the secret is required when verification is on
    UNIQUE_WEBHOOK_VERIFY_SIGNATURE: bool = False
    UNIQUE_WEBHOOK_ENDPOINT_SECRET: str = ""

    # App
    APP_NAME: str = "rm-agent"
    VERSION: str = "0.1.0"
    DESCRIPTION: str = "RM Agent for relationship managers."
    DEBUG: bool = False
    RELOAD: bool = False
    BACKEND_CORS_ORIGINS: list[str] = []

    # Logging
    LOG_LEVEL: str = "info"
    ENABLE_FILE_LOGGING: bool = True
    LOG_FILE: str = "logs/app.log"
    # json: one JSON object per line with correlation/trace ids, for ELK. text: readable lines for local work.
    LOG_FORMAT: str = "json"
    # "short" logs only the first/last LOG_PAYLOAD_EDGE_CHARS chars of prompts, replies and tool results; "full" logs all.
    LOG_PAYLOAD_MODE: str = LOG_PAYLOAD_MODE_FULL
    LOG_PAYLOAD_EDGE_CHARS: int = 200

    # Compliance audit stream (one record per query); separate file/index with stricter retention and access.
    AUDIT_ENABLED: bool = False
    AUDIT_LOG_FILE: str = ""

    # Arize AX observability (ARIZE_LOCAL_MODE sends the same traces to a local Phoenix collector instead)
    ARIZE_ENABLED: bool = True
    ARIZE_PROJECT_NAME: str = "rm-agent"
    ARIZE_LOCAL_MODE: bool = False
    ARIZE_OTLP_ENDPOINT: str = "http://127.0.0.1:6006/v1/traces"
    ARIZE_DEPLOYED_OTLP_ENDPOINT: str = "https://arize-ax-poc-31f30057.data.cloud.net.intra/v1/traces"
    ARIZE_SPACE_ID: str = "U3BhY2U6MzA6MW1ndw=="
    ARIZE_API_KEY: str = ""
    # What spans send to Arize: "full" prompts, inputs, outputs and tool arguments; "short" the same, trimmed to
    # ARIZE_CONTENT_EDGE_CHARS at each end; "partial" the query's own input and output only, nothing from the
    # nodes, agents, tools and LLM calls inside it; "off" none of them. Attributes, token counts, statuses and
    # failure messages are always sent. "true"/"false" still read as full/off.
    ARIZE_CAPTURE_MESSAGE_CONTENT: str = "full"
    ARIZE_CONTENT_EDGE_CHARS: int = 200
    # llm.provider on LLM spans. Arize matches cost configs on llm.model_name (+ this value when the config sets a
    # provider), so it must equal the provider entered in the custom model config. Empty: the LLM_PROVIDER name.
    ARIZE_LLM_PROVIDER: str = ""
    # LangChain auto-instrumentation duplicates the spans this app already writes for every node and LLM call.
    ARIZE_LANGCHAIN_AUTO_INSTRUMENT: bool = False
    # When the provider returns no token usage, counts are estimated for cost tracking: about 4 characters per
    # token by default, or tiktoken when enabled (its vocabulary must be cached or downloadable).
    ARIZE_TIKTOKEN_ESTIMATE: bool = False

    # Comma-separated models each provider serves (besides UNIQUE_MODEL_NAME / LLMAAS_MODEL); a model may be in both.
    UNIQUE_MODELS: str = "mistral-medium-3-5-0, gemma-4-31b-it"
    LLMAAS_MODELS: str = "nemotron-3-super-120b, gemma-4-31b-it, qwen3-8-27b-fp8, mistral-medium-3-5-0, muse-glimmer-30b"
    # Tried in order when the primary model call fails
    LLM_FALLBACK_MODELS: str = "nemotron-3-super-120b, gemma-4-31b-it, mistral-medium-3-5-0, qwen3-8-27b-fp8, muse-glimmer-30b"
    LLMAAS_TEMPERATURE: float = 0.3
    LLMAAS_MAX_TOKENS: int = 100000

    # Chat UI feedback in the Unique chat
    UNIQUE_STEPS_ENABLED: bool = True
    UNIQUE_PROGRESS_ENABLED: bool = True
    UNIQUE_STREAM_REPLY: bool = True
    UNIQUE_STREAM_CHUNK_WORDS: int = 400
    # Real streaming of the final answer by Unique (Integrated.chat_stream_completion) when the answer's model is
    # served by Unique; LLMaaS / fallback models keep the UNIQUE_STREAM_REPLY replay above.
    UNIQUE_NATIVE_STREAMING: bool = True

    # Admin agent / CLM chat
    ADMIN_CLM_CHAT_ID: str = ""
    # False: every admin query opens a new CLM chat, so earlier questions (of any RM) never leak into the CLM's
    # context and parallel turns cannot read each other's answers. True: reuse ADMIN_CLM_CHAT_ID.
    ADMIN_CLM_REUSE_CHAT: bool = False
    # Field the CLM answer is awaited on. completedAt is set after the CLM's post-processing, when the inline
    # <sup>k</sup> markers and the references are final; stoppedStreamingAt can return before references exist.
    ADMIN_CLM_STOP_CONDITION: str = "completedAt"

    # Conversation history read from the Unique chat: recent turns verbatim, older ones summarised by the LLM.
    UNIQUE_HISTORY_ENABLED: bool = True
    HISTORY_RAW_TURNS: int = 3
    # Character budget for the older turns sent to the summariser; the oldest turns are dropped to fit it, and
    # the last turn kept is never split, so the total can run past this by up to one turn.
    HISTORY_SUMMARY_MAX_CHARS: int = 200000
    # Length the rolling summary is kept under (words); the summariser drops the least useful details to stay in it.
    HISTORY_SUMMARY_MAX_WORDS: int = 400
    HISTORY_SUMMARY_TIMEOUT_SECONDS: float = 40.0
    # Reading the chat history from Unique. Past this limit (or on any error) a warning is logged and the turn goes
    # on without that history; the summary of older turns keeps its own limit above.
    HISTORY_FETCH_TIMEOUT_SECONDS: float = 20.0

    # Postgres: stores only the rolling chat-history summary (table chat_history_summary).
    POSTGRES_ENABLED: bool = False
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = ""
    POSTGRES_DATABASE: str = "rm_agent"
    DB_ECHO: bool = False
    DB_STARTUP_REQUIRED: bool = False
    DB_CONNECT_TIMEOUT_SECONDS: int = 3

    # Graph runtime
    GRAPH_CHECKPOINTER_ENABLED: bool = True
    # Whole turn: history load plus every graph node, until the answer is ready. Past it the RM gets a reply saying
    # the request timed out and which steps could not be completed.
    TURN_TIMEOUT_SECONDS: float = 300.0
    # Time limit of each graph node. NODE_TIMEOUT_OVERRIDES gives every node its own limit (change one value to tune
    # that node); a node left out of it uses NODE_TIMEOUT_SECONDS. Set in .env, it replaces this whole dict (JSON),
    # e.g. NODE_TIMEOUT_OVERRIDES={"admin_agent": 180, "final_agent": 150}.
    # An agent past its limit is reported as "not retrieved" and the turn goes on; reduce_outputs and
    # sufficiency_check go on with their fallback; any other node ends the turn with the timeout reply.
    NODE_TIMEOUT_SECONDS: float = 120.0
    NODE_TIMEOUT_OVERRIDES: dict[str, float] = {
        "orchestrator": 90.0,  # reads the question and plans which agents run
        "portfolio_agent": 120.0,
        "client_interaction_agent": 90.0,
        "admin_agent": 120.0,  # also how long the CLM assistant's answer is awaited
        "reduce_outputs": 120.0,  # condenses large evidence (map-reduce)
        "sufficiency_check": 90.0,
        "final_agent": 120.0,  # writes the answer
        # Bookkeeping nodes: no LLM or tool call, they never come near the limit.
        "stage_dispatch": 60.0,
        "stage_join": 60.0,
        "direct_reply": 60.0,
        "safe_decline": 60.0,
        "ask_human": 60.0,
    }
    # Model each node runs on, keyed exactly like NODE_TIMEOUT_OVERRIDES. A node left out, or set to "", runs on
    # the usual chain (the model the RM picked for the turn, else LLM_FALLBACK_MODELS). A node with a model runs
    # that one first and keeps the rest of the chain behind it, so a model that fails still falls back. The model
    # need not appear in UNIQUE_MODELS / LLMAAS_MODELS: one that does not is served by LLM_PROVIDER. Only nodes
    # that call a model are listed; admin_agent is left out because it asks the CLM assistant, not a model here.
    # Set in .env, it replaces this whole dict (JSON), e.g. NODE_MODEL_OVERRIDES={"final_agent": "gemma-4-31b-it"}.
    NODE_MODEL_OVERRIDES: dict[str, str] = {
        "orchestrator": "mistral-medium-3-5-0",
        "portfolio_agent": "mistral-medium-3-5-0",
        "client_interaction_agent": "mistral-medium-3-5-0",
        "reduce_outputs": "mistral-medium-3-5-0",
        "sufficiency_check": "mistral-medium-3-5-0",
        "final_draft": "mistral-medium-3-5-0",
        "final_agent": "mistral-medium-3-5-0",
    }

    # Agent loop
    # Reason -> tool call -> observe rounds per agent. An agent that still has tool calls pending when the last
    # round is used up gets one extra LLM call to write its summary, so this is N steps, up to N+1 LLM calls.
    MAX_AGENT_ITERATIONS: int = 3
    # Extra retrieval rounds the sufficiency check may ask for. Each round is checked, so N re-plans means the
    # sufficiency check runs up to N+1 times in a turn: 1 means at most 2 checks.
    AGENT_MAX_REPLAN_LOOPS: int = 1
    # Default time limit of one tool call, for every tool the agents use.
    AGENT_TOOL_TIMEOUT_SECONDS: float = 100.0
    AGENT_MAX_PARALLEL_TOOL_CALLS: int = 8
    # Safety cap per tool output in the evidence. With map-reduce on it is applied only when consolidation could not
    # bring the evidence within the context budget; otherwise the LLM consolidation decides what is kept.
    AGENT_EVIDENCE_MAX_CHARS_PER_SOURCE: int = 40000
    AGENT_STRUCTURED_OUTPUT_ATTEMPTS: int = 2

    # Call-level retries: only retryable errors (timeouts, connection drops, 5xx, 429), exponential back-off + jitter.
    LLM_MAX_RETRIES: int = 2
    LLM_RETRY_BASE_DELAY: float = 1.0
    LLM_RETRY_BACKOFF_MULTIPLIER: float = 2.0
    LLM_RETRY_MAX_DELAY: float = 60.0
    RETRY_JITTER_RATIO: float = 0.25
    TOOL_MAX_RETRIES: int = 3
    TOOL_RETRY_BASE_DELAY: float = 1.0
    TOOL_RETRY_MAX_DELAY: float = 30.0
    # Off by default: every retry of a timed-out call waits another full AGENT_TOOL_TIMEOUT_SECONDS.
    TOOL_RETRY_ON_TIMEOUT: bool = False
    ADMIN_AGENT_MAX_RETRIES: int = 1

    # Server-level circuit breaker: after this many failed calls in a row a dependency is skipped for the cooldown.
    CIRCUIT_BREAKER_FAILURE_THRESHOLD: int = 5
    CIRCUIT_BREAKER_COOLDOWN_SECONDS: float = 60.0

    # --- MCP tools (app/tools/mcp) ---
    # Comma-separated Unique MCP server ids each agent may use (placeholders: replace with the real ids).
    # If none of them is enabled for the chat, the agent skips its lookup and the RM is asked to connect it.
    MCP_PORTFOLIO_SERVER_IDS: str = "aaa-mcp-server-id"
    MCP_CLIENT_INTERACTION_SERVER_IDS: str = "outlook-mcp-server-id,fano-mcp-server-id"
    # OR: a tool whose payload entry carries "agent": <this value> (next to the tool's name) belongs to the agent
    # too, whatever its server id, so a re-created server is still found.
    MCP_PORTFOLIO_AGENT_TAG: str = "portfolio"
    MCP_CLIENT_INTERACTION_AGENT_TAG: str = "client_interaction"

    # Map-reduce of large data (app/components/map_reduce): at the agent level for tool results, and over the
    # merged evidence of all agents. Token figures are estimates (MAP_REDUCE_CHARS_PER_TOKEN).
    MAP_REDUCE_ENABLED: bool = True
    MAP_REDUCE_CONTEXT_WINDOW_TOKENS: int = 128000
    # Share of the window tool results may fill inside one agent run (the rest is prompt, reasoning, answer).
    MAP_REDUCE_AGENT_CONTEXT_SHARE: float = 0.5
    MAP_REDUCE_TRIGGER_TOKENS: int = 40000  # one result, or one step's results together, above this is reduced
    MAP_REDUCE_MIN_TOKENS: int = 4000  # results below this are never reduced
    MAP_REDUCE_CHUNK_TOKENS: int = 30000  # per map call; smaller chunks extract more reliably
    MAP_REDUCE_MAX_PARALLEL: int = 4
    MAP_REDUCE_MAX_DEPTH: int = 3
    MAP_REDUCE_CHARS_PER_TOKEN: float = 3.5
    # The JSON agent condenses the portfolio agent's large tool results instead of map-reduce, which stays its
    # fallback. Needs MAP_REDUCE_ENABLED. Input mode: app/constants.py; settings: app/services/json_agent_reducer.py.
    JSON_AGENT_ENABLED: bool = True

    @property
    def LOG_PAYLOAD_FULL(self) -> bool:
        return self.LOG_PAYLOAD_MODE.strip().lower() == LOG_PAYLOAD_MODE_FULL

    @property
    def LLM_FALLBACK_MODELS_LIST(self) -> list:
        """Return fallback model names from LLM_FALLBACK_MODELS."""
        if not self.LLM_FALLBACK_MODELS:
            return []
        return [
            m.strip()
            for m in self.LLM_FALLBACK_MODELS.split(",")
            if m.strip()
        ]

    @property
    def ARIZE_EFFECTIVE_OTLP_ENDPOINT(self) -> str:
        """Resolve the OTLP endpoint based on local/deployed mode."""
        if self.ARIZE_LOCAL_MODE:
            return self.ARIZE_OTLP_ENDPOINT
        return (
            self.ARIZE_DEPLOYED_OTLP_ENDPOINT
            or self.ARIZE_OTLP_ENDPOINT
        )

    @property
    def ARIZE_EFFECTIVE_OTLP_HEADERS(self) -> dict[str, str]:
        """Resolve OTLP headers for the trace exporter based on mode."""
        if self.ARIZE_LOCAL_MODE:
            return {}

        headers: dict[str, str] = {}
        if self.ARIZE_SPACE_ID.strip():
            headers["space_id"] = self.ARIZE_SPACE_ID.strip()
        if self.ARIZE_API_KEY.strip():
            headers["api_key"] = self.ARIZE_API_KEY.strip()
        return headers

    REQUIRED_UNIQUE_KEYS: ClassVar[tuple[str, ...]] = (
        "UNIQUE_API_BASE_URL",
        "UNIQUE_MODEL_NAME",
        "UNIQUE_APP_ID",
        "UNIQUE_APP_KEY",
    )

    def default_model_for(self, provider: Optional[str] = None) -> str:
        """Configured model name of the given (default: active) LLM provider."""
        active = (provider or self.LLM_PROVIDER).strip().lower()
        return (self.LLMAAS_MODEL if active == LLM_PROVIDER_OPENAI else self.UNIQUE_MODEL_NAME).strip()

    def models_for(self, provider: str) -> list[str]:
        """Models the provider serves: its configured model plus UNIQUE_MODELS / LLMAAS_MODELS."""
        listed = self.LLMAAS_MODELS if provider == LLM_PROVIDER_OPENAI else self.UNIQUE_MODELS
        names = [self.default_model_for(provider), *listed.split(",")]
        return [name.strip() for name in names if name.strip()]

    def missing_llm_settings(self) -> list[str]:
        """Required settings of the active LLM provider that are not set."""
        if self.LLM_PROVIDER.strip().lower() == LLM_PROVIDER_OPENAI:
            return [
                key
                for key in ("LLMAAS_BASE_URL", "LLMAAS_API_KEY", "LLMAAS_MODEL")
                if not str(getattr(self, key, "")).strip()
            ]
        return [key for key in self.REQUIRED_UNIQUE_KEYS if not str(getattr(self, key, "")).strip()]

    def missing_runtime_settings(self) -> dict[str, list[str]]:
        """Return missing runtime keys grouped by concern.

        This is intentionally non-throwing so the app can boot in
        scaffold mode.
        """
        missing_provider = self.missing_llm_settings()

        missing_arize: list[str] = []
        if self.ARIZE_ENABLED:
            if not self.ARIZE_EFFECTIVE_OTLP_ENDPOINT.strip():
                if self.ARIZE_LOCAL_MODE:
                    missing_arize.append("ARIZE_OTLP_ENDPOINT")
                else:
                    missing_arize.append(
                        "ARIZE_DEPLOYED_OTLP_ENDPOINT "
                        "(or ARIZE_OTLP_ENDPOINT)"
                    )

            if not self.ARIZE_LOCAL_MODE:
                if not self.ARIZE_SPACE_ID.strip():
                    missing_arize.append("ARIZE_SPACE_ID")
                if not self.ARIZE_API_KEY.strip():
                    missing_arize.append("ARIZE_API_KEY")

        return {
            "provider": missing_provider,
            "arize": missing_arize,
        }


settings = Settings()
