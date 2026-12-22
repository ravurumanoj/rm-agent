from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.constants import RUN_STATUS_RUNNING
from app.db.session import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ChatHistorySummary(Base):
    """Rolling summary of the older turns of one Unique chat; one row per (chat, assistant), overwritten in place.

    `summarized_turns` is how many turns, counted from the start of the chat, the summary covers. The next update
    reads it to know which turns are still to be folded in, so a failed update is simply caught up on later.
    """

    __tablename__ = "chat_history_summary"

    chat_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    assistant_id: Mapped[str] = mapped_column(String(128), primary_key=True, default="")
    user_id: Mapped[str] = mapped_column(String(128), default="")
    user_name: Mapped[str] = mapped_column(String(256), default="")
    correlation_id: Mapped[str] = mapped_column(String(128), default="")  # the turn that last wrote this row
    summarized_turns: Mapped[int] = mapped_column(Integer, default=0)
    summary: Mapped[str] = mapped_column(Text, default="")
    # Indexed because the retention sweeper purges on it.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)


# ---------------------------------------------------------------------------
# AUDIT-DISABLED: the compliance audit trail is switched off (AUDIT_ENABLED=false).
#
# Commenting the model out is what keeps the table out of Base.metadata, so init_db()/create_all() no longer
# creates `query_audit` or its three indexes. The other three models here are untouched and still created.
#
# To restore, uncomment this class and the matching AUDIT-DISABLED blocks in:
#   app/services/retention.py   (the QueryAudit import and its RetentionRule)
#   app/graph/runner.py         (the query_audit import and the two write call sites)
# `SmallInteger` and `JSONB` in the imports above are used only by this class, so they read as unused until it
# comes back; they are left in place on purpose.
# ---------------------------------------------------------------------------
# class QueryAudit(Base):
#     """One insert-only row per turn: the compliance record of what the assistant did.
#
#     It never holds what the RM asked or what the assistant replied. Instead it holds the ids of those messages,
#     so an auditor opens them in Unique, which is the system of record for the text. What it does hold is the
#     shape of the turn: who asked, which accounts were touched, which agents and tools ran, what the guardrails
#     caught, and how it ended — including when it ended badly, which is the case a trail most needs to show.
#
#     Written for every terminal outcome (completed, cancelled, timed_out, failed), never updated afterwards. The
#     one exception to insert-only is the retention sweep, which deletes rows past QUERY_AUDIT_RETENTION_DAYS.
#     """
#
#     __tablename__ = "query_audit"
#     __table_args__ = (
#         # "Everything this RM did between two dates" — the most-run audit query.
#         Index("ix_query_audit_user_time", "user_id", "occurred_at"),
#         # Only the flagged rows, so the alerting query stays small whatever the table grows to.
#         Index("ix_query_audit_guardrail", "occurred_at", postgresql_where=text("guardrail_triggered")),
#         # "Every turn that touched account 1111" — WHERE account_ids @> '["1111"]' — as an index lookup.
#         Index("ix_query_audit_accounts", "account_ids", postgresql_using="gin"),
#     )
#
#     id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
#     # Always present, and the join key to every log line and span of this turn.
#     correlation_id: Mapped[str] = mapped_column(String(128), unique=True)
#     # Absent when tracing is off, so nullable on purpose; never rely on it as a key.
#     trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
#     occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
#     entrypoint: Mapped[str] = mapped_column(String(16), default="")
#
#     user_id: Mapped[str] = mapped_column(String(128), default="")  # the RM who asked
#     user_name: Mapped[str] = mapped_column(String(256), default="")
#     company_id: Mapped[str] = mapped_column(String(128), default="")
#
#     # Pointers to the conversation instead of a copy of it.
#     chat_id: Mapped[str] = mapped_column(String(128), default="", index=True)
#     assistant_id: Mapped[str] = mapped_column(String(128), default="")
#     user_message_id: Mapped[str] = mapped_column(String(128), default="")
#     message_id: Mapped[str] = mapped_column(String(128), default="")
#
#     intent: Mapped[str] = mapped_column(String(32), default="")  # data_request / unsafe / out_of_scope / ...
#     outcome: Mapped[str] = mapped_column(String(32), default="")
#     status: Mapped[str] = mapped_column(String(16), default="")  # completed / cancelled / timed_out / failed
#     # A short code, never a message: messages can carry the content this table must not hold.
#     failure_kind: Mapped[str | None] = mapped_column(String(64), nullable=True)
#
#     # What client data the turn reached. account_ids answers "every access to this account".
#     account_ids: Mapped[list] = mapped_column(JSONB, default=list)
#     agents_used: Mapped[list] = mapped_column(JSONB, default=list)
#     tools_called: Mapped[dict] = mapped_column(JSONB, default=dict)  # {tool_name: call_count}
#
#     guardrail_triggered: Mapped[bool] = mapped_column(Boolean, default=False)
#     guardrail_categories: Mapped[list] = mapped_column(JSONB, default=list)
#     sufficiency_verdict: Mapped[str] = mapped_column(String(16), default="")
#     grounding_issue_count: Mapped[int] = mapped_column(SmallInteger, default=0)
#
#     model: Mapped[str] = mapped_column(String(64), default="")  # which model answered
#     total_tokens: Mapped[int] = mapped_column(Integer, default=0)


class ClientContact(Base):
    """An account-ID-to-client-email mapping the RM gave, used to target the Outlook mailbox search.

    Private to one RM: the key is (user_id, account_id, email). Two RMs can hold different addresses for the same
    account without ever seeing each other's.

    Nothing is deleted. A superseded or removed mapping is flipped to is_active=false and keeps its chat_id and
    message_id, so the exact message a mapping came from can always be opened and read back.
    """

    __tablename__ = "client_contact"
    __table_args__ = (
        # The lookup done on every turn that mentions an account.
        Index("ix_client_contact_owner_account", "user_id", "account_id", "is_active"),
        # One live row per address per account per RM; superseded rows are exempt, so history can sit beside it.
        Index(
            "uq_client_contact_active",
            "user_id",
            "account_id",
            "email",
            unique=True,
            postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(128), index=True)  # the RM who owns this mapping
    account_id: Mapped[str] = mapped_column(String(128))
    email: Mapped[str] = mapped_column(String(320))  # stored lowercased; 320 is the practical maximum
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Where the mapping came from, so it can be inspected later. The RM's sentence itself is not copied here:
    # the chat and message ids point at it in Unique, which is the system of record for what was said.
    chat_id: Mapped[str] = mapped_column(String(128), default="")
    message_id: Mapped[str] = mapped_column(String(128), default="")
    correlation_id: Mapped[str] = mapped_column(String(128), default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class GraphRunCheckpoint(Base):
    """One row per in-flight turn, so a turn interrupted by a crash can be picked up and finished.

    The row is written at stage boundaries and DELETED as soon as the turn completes, so the table only ever
    holds runs that are genuinely in flight. What survives is a run whose pod died: the recovery sweeper finds
    it by a stale `heartbeat_at`, claims it and re-enters the graph at `resume_from`.
    """

    __tablename__ = "graph_run_checkpoint"
    __table_args__ = (
        # The recovery sweeper's lookup: stale runs in a resumable state.
        Index("ix_graph_run_checkpoint_status_heartbeat", "status", "heartbeat_at"),
    )

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # Not the primary key: an RM can send a second message while the first is still running, and each run needs
    # its own row.
    session_id: Mapped[str] = mapped_column(String(128), index=True)
    assistant_id: Mapped[str] = mapped_column(String(128), default="")
    user_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    user_name: Mapped[str] = mapped_column(String(256), default="")
    correlation_id: Mapped[str] = mapped_column(String(128), default="")  # ties the row to the original trace

    # running / resuming while in flight; completed / failed once the turn is over. A terminal row is kept for
    # inspection until the retention sweep removes it, and is never picked up for resume.
    status: Mapped[str] = mapped_column(String(16), default=RUN_STATUS_RUNNING)
    # Graph node the resumed run re-enters at; cleared when the turn reaches a terminal state.
    resume_from: Mapped[str] = mapped_column(String(32), default="")
    # The model the RM asked for, as its own column so "which model answered this" is a query, not a JSON dig.
    model: Mapped[str] = mapped_column(String(64), default="")
    outcome: Mapped[str] = mapped_column(String(32), default="")  # answer / declined / clarification / ...
    # Denormalised out of `state` so the sweeper can report progress without parsing the snapshot.
    current_stage: Mapped[int] = mapped_column(Integer, default=0)
    replan_count: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=0)  # resume attempts made so far

    user_message: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(Text, default="{}")  # JSON of the whole GraphState
    # JSON of where the reply goes (UniqueChatContext). Without it a resumed run has nowhere to deliver its
    # answer: the placeholder message id only ever existed in the original webhook payload.
    chat_context: Mapped[str] = mapped_column(Text, default="{}")

    claimed_by: Mapped[str] = mapped_column(String(64), default="")  # instance holding the resume lease
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Refreshed on every checkpoint write; a stale value is how a crashed run is detected.
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The retention clock. It is refreshed on every write, so for a finished run it is effectively finished_at.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, index=True)
