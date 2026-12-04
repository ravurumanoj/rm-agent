"""Schemas produced by the orchestrator: routing decision, execution plan and clarification state."""

from __future__ import annotations

import re
from typing import Literal, get_args

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from app.constants import (
    AGENT_PORTFOLIO,
    CONTACT_INTENTS,
    EMAIL_PATTERN,
    EXEC_MODE_NONE,
    EXEC_MODE_PARALLEL,
    EXEC_MODE_SEQUENTIAL,
    EXEC_MODE_SINGLE,
    INTENT_DATA_REQUEST,
    INTENT_GREETING,
    INTENT_NEEDS_CLARIFICATION,
    INTENT_OUT_OF_SCOPE,
    INTENT_UNSAFE,
    VALID_AGENTS,
)

AgentId = Literal["portfolio", "client_interaction", "admin"]
TurnIntent = Literal["greeting", "out_of_scope", "unsafe", "data_request", "needs_clarification"]
ContactIntent = Literal["add", "update", "delete"]

assert set(get_args(AgentId)) == VALID_AGENTS, "AgentId must stay in sync with constants.VALID_AGENTS"
assert set(get_args(ContactIntent)) == set(CONTACT_INTENTS), "ContactIntent must stay in sync with constants"

# Safety net for IDs the model returned as one combined string; spaces and periods are left to the prompt
# because they can also appear inside a single label or ID.
_PORTFOLIO_ID_SEPARATORS = re.compile(r"[,;|\n\t]+")
_PORTFOLIO_ID_EDGE_CHARS = " .:'\"`()[]<>"


class ContactMapping(BaseModel):
    """An account-id-to-client-email mapping the RM typed in their message.

    The email is only ever copied from the RM's own words; app/services/contacts.py rejects any value that does
    not appear verbatim in the message, so a mistyped or invented address can never reach a mailbox search.
    """

    account_id: str = Field(
        ...,
        description="The account / portfolio ID this email belongs to, copied exactly as the RM wrote it.",
    )
    email: str = Field(
        ...,
        description="The client email address, copied character for character from the RM's message.",
    )
    intent: ContactIntent = Field(
        default="add",
        description=(
            "add: the RM is giving an address, including any phrasing that does not clearly say to replace or "
            "remove one. update: the RM explicitly corrects or replaces the stored address ('not X but Y', "
            "'change it to', 'replace'). delete: the RM explicitly asks to remove the address."
        ),
    )

    @field_validator("account_id", "email")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip().strip(_PORTFOLIO_ID_EDGE_CHARS)

    @field_validator("email")
    @classmethod
    def _valid_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not EMAIL_PATTERN.fullmatch(value):
            raise ValueError(f"'{value}' is not a valid email address; copy it exactly as the RM typed it.")
        return value


class ExtractedEntities(BaseModel):
    """Entities the orchestrator pulled out of the conversation to scope the agents."""

    client_id: str | None = Field(
        default=None,
        description="Client identifier exactly as given in the message, history or request context. Null if unknown.",
    )
    portfolio_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Every portfolio / account ID the RM typed for this request, one ID per item, copied exactly as written "
            "(same case, leading zeros and hyphens), de-duplicated, in the RM's order. Empty if none."
        ),
    )
    expected_portfolio_count: int | None = Field(
        default=None,
        description=(
            "Number of portfolios the RM states or implies (e.g. 'my 4 accounts' = 4, 'both portfolios' = 2). "
            "Null when no number is stated or implied."
        ),
    )
    time_range: str | None = Field(
        default=None,
        description="Time window the RM cares about, e.g. 'last quarter', 'YTD'. Null if not stated.",
    )
    topics: list[str] = Field(
        default_factory=list,
        description="Key topics or concerns in the request, e.g. 'underperformance', 'rebalancing'.",
    )
    proceed_without_client_email: bool = Field(
        default=False,
        description=(
            "True only when the assistant has ALREADY asked this conversation for a client email address and the "
            "RM chose not to give one — they said to go ahead anyway, said they do not have it, or simply asked "
            "for something else. It stops the same question being put a second time, so the turn continues using "
            "meetings and call transcripts. Leave it false when no such question has been asked yet."
        ),
    )
    contact_mappings: list[ContactMapping] = Field(
        default_factory=list,
        description=(
            "Account-ID-to-client-email mappings the RM typed in THIS message, one entry per pair. Empty unless "
            "the latest message actually contains an email address. Never copy one from the history or from an "
            "earlier reply."
        ),
    )
    # Set by the code, never by the model: app/graph/nodes/terminal_nodes.py sets it when a question put to the
    # RM went unanswered and the turn is going on with the IDs it already has.
    proceed_with_partial_scope: bool = Field(
        default=False,
        description=(
            "True only when the RM was asked for the missing portfolio IDs and did not answer, so the turn runs "
            "on the IDs already known and the answer says it covered only part of the request. Never set this "
            "yourself: ask instead."
        ),
    )

    @field_validator("portfolio_ids")
    @classmethod
    def _split_and_dedupe_portfolio_ids(cls, values: list[str]) -> list[str]:
        ids: list[str] = []
        for value in values:
            for part in _PORTFOLIO_ID_SEPARATORS.split(value):
                part = part.strip(_PORTFOLIO_ID_EDGE_CHARS)
                if part and part not in ids:
                    ids.append(part)
        return ids


class PlanStep(BaseModel):
    """One unit of work assigned to one agent."""

    agent: AgentId = Field(..., description="Agent that executes this step.")
    objective: str = Field(
        ...,
        description="Self-contained instruction for the agent: what to retrieve and why, scoped to the query.",
    )
    extra_instruction: str = Field(
        default="",
        description="Additional guidance, e.g. a re-fetch instruction from the sufficiency check. Empty on first pass.",
    )


class ExecutionStage(BaseModel):
    """Steps in one stage run concurrently; stages run in order."""

    steps: list[PlanStep] = Field(..., min_length=1, description="Independent steps to run in parallel.")


class ExecutionPlan(BaseModel):
    """Ordered stages. One stage with one step is 'single', one stage with many is 'parallel', many stages is 'sequential'."""

    stages: list[ExecutionStage] = Field(
        default_factory=list,
        description=(
            "Ordered stages. Put agents whose data is independent in the same stage. "
            "Put an agent in a later stage only if it needs the output of an earlier stage."
        ),
    )

    @model_validator(mode="after")
    def _dedupe_agents(self) -> "ExecutionPlan":
        seen: set[str] = set()
        cleaned: list[ExecutionStage] = []
        for stage in self.stages:
            steps = []
            for step in stage.steps:
                if step.agent in seen:
                    continue
                seen.add(step.agent)
                steps.append(step)
            if steps:
                cleaned.append(ExecutionStage(steps=steps))
        self.stages = cleaned
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def mode(self) -> str:
        if not self.stages:
            return EXEC_MODE_NONE
        if len(self.stages) > 1:
            return EXEC_MODE_SEQUENTIAL
        return EXEC_MODE_SINGLE if len(self.stages[0].steps) == 1 else EXEC_MODE_PARALLEL

    @property
    def agents(self) -> list[str]:
        return [step.agent for stage in self.stages for step in stage.steps]

    @property
    def is_empty(self) -> bool:
        return not self.stages


class ClarificationForm(BaseModel):
    """How to put a question to the RM as a form card they answer without leaving the turn.

    Filled whenever intent is needs_clarification. Options become a selector, so the RM picks instead of
    typing; leaving them out gives a plain text box, which is the right shape for an open question.
    """

    options: list[str] = Field(
        default_factory=list,
        description=(
            "Two to five short choices the RM picks from, each a complete answer in itself (for example "
            "'Last quarter' / 'Year to date', or 'Mrs A Smith - PF-1001' / 'Mr B Smith - PF-2002'). Leave empty "
            "when the answer cannot be listed, such as asking for IDs the RM has to type."
        ),
    )
    allow_text: bool = Field(
        default=True,
        description="Also offer a free-text box next to the options, for an answer none of them covers.",
    )
    default_option: str = Field(
        default="",
        description=(
            "The option to assume, word for word from options, if the RM does not answer in time. Set it only "
            "when going ahead on that assumption is safe and obvious. Leave it empty when a wrong guess would "
            "mislead the RM, when the choice changes whose data is read, or when there are no options."
        ),
    )


class OrchestratorDecision(BaseModel):
    """Single decision schema returned by the orchestrator in every phase."""

    reasoning: str = Field(
        ...,
        description=(
            "Internal note, never shown to the RM. Brief justification: result of the safety and scope checks, "
            "where each portfolio ID came from, and which agents run in which stage and why."
        ),
    )
    intent: TurnIntent = Field(
        ...,
        description=(
            "Decided by the ordered checks in the system prompt, first match wins. unsafe: any part matches the "
            "unsafe list. out_of_scope: any part is clearly out of scope (a work question the firm's internal "
            "documents could answer is in scope). greeting: only a greeting, small talk, thanks, a goodbye, a "
            "question about what you can do, or one answerable from the request context alone such as which "
            "client email address is on file. needs_clarification: in scope but a mandatory detail is missing. "
            "data_request: in scope and the agents can answer it."
        ),
    )
    resolved_query: str = Field(
        default="",
        description=(
            "The RM's request rewritten as one standalone question with client, portfolio IDs and period made "
            "explicit. Required for data_request, also filled for needs_clarification, empty otherwise."
        ),
    )
    conversation_summary: str = Field(
        default="",
        description=(
            "Facts from the earlier conversation that the agents need for this request: clients and portfolios "
            "discussed, findings already shared, decisions and open points. At most 5 short sentences. "
            "Empty when there is no history or nothing in it is relevant."
        ),
    )
    entities: ExtractedEntities = Field(default_factory=ExtractedEntities, description="Entities extracted for scoping.")
    plan: ExecutionPlan | None = Field(
        default=None,
        description="Execution plan. Required when intent is data_request; null for every other intent.",
    )
    direct_reply: str | None = Field(
        default=None,
        description=(
            "Required for greeting, out_of_scope and unsafe: the complete reply shown to the RM. "
            "Null for other intents."
        ),
    )
    clarification_question: str | None = Field(
        default=None,
        description=(
            "Required for needs_clarification: one message to the RM that states what is already known and exactly "
            "what is missing. Null for other intents."
        ),
    )
    clarification: ClarificationForm | None = Field(
        default=None,
        description=(
            "Fill this alongside clarification_question so the RM can answer in one tap instead of typing. "
            "Null for other intents, and null when the question has no listable answers."
        ),
    )

    @model_validator(mode="after")
    def _require_fields_for_intent(self) -> "OrchestratorDecision":
        if self.intent in (INTENT_GREETING, INTENT_OUT_OF_SCOPE, INTENT_UNSAFE) and not (self.direct_reply or "").strip():
            raise ValueError(f"direct_reply is required when intent is {self.intent}")
        if self.intent == INTENT_NEEDS_CLARIFICATION and not (self.clarification_question or "").strip():
            raise ValueError("clarification_question is required when intent is needs_clarification")
        if self.intent == INTENT_DATA_REQUEST:
            if self.plan is None or self.plan.is_empty:
                raise ValueError("plan with at least one step is required when intent is data_request")
            if not self.resolved_query.strip():
                raise ValueError("resolved_query is required when intent is data_request")
            self._check_portfolio_scope()
        return self

    def _check_portfolio_scope(self) -> None:
        """Portfolio tools need IDs, and a stated portfolio count must be fully covered before running.

        Both checks only apply to a plan that actually fetches portfolio data. A plan without that agent — an
        admin-only answer about a policy or a procedure, say — needs no ID at all, even when the RM mentioned
        a number of accounts somewhere else in the same message.
        """
        if AGENT_PORTFOLIO not in self.plan.agents:
            return
        ids = self.entities.portfolio_ids
        if not ids:
            raise ValueError(
                "The plan uses the portfolio agent but entities.portfolio_ids is empty. Extract the IDs the RM typed, "
                "or set intent to needs_clarification and ask the RM for them."
            )
        if self.entities.proceed_with_partial_scope:
            return  # the RM was asked for the rest and did not answer; the answer will say it is partial
        expected = self.entities.expected_portfolio_count
        if expected and len(ids) < expected:
            raise ValueError(
                f"The RM expects {expected} portfolios but only {len(ids)} IDs were extracted ({', '.join(ids)}). "
                "Set intent to needs_clarification and ask for the missing IDs, naming the ones already received."
            )


class PendingClarification(BaseModel):
    """Remembered between turns when the assistant asked the RM a question."""

    original_query: str = Field(..., description="The RM request that triggered the clarification.")
    question: str = Field(..., description="The question that was put to the RM.")
    entities: ExtractedEntities = Field(
        default_factory=ExtractedEntities,
        description="Entities already known when the question was asked.",
    )
