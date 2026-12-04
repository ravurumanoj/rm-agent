"""Text renderings of entities, plans, agent results and sufficiency verdicts for prompts."""

from __future__ import annotations

from typing import Any

from app.components.resilience import AUTH_REQUIRED, CIRCUIT_OPEN, ENTITLEMENT_DENIED, TIMED_OUT, ErrorKind
from app.constants import AGENT_DISPLAY_NAMES, AGENT_ORDER, AGENT_TERMINATED_TIMEOUT
from app.schemas.agent_io import AgentResult
from app.schemas.hitl import HitlAnswer
from app.schemas.orchestrator import ExecutionPlan, ExtractedEntities
from app.schemas.sufficiency import RefetchInstruction, SufficiencyVerdict
from app.services.citations import strip_source_ref_tokens
from app.utils.datetime_utils import current_datetime_line


def format_entities(entities: ExtractedEntities) -> str:
    lines = []
    if entities.client_id:
        lines.append(f"- client_id: {entities.client_id}")
    if entities.portfolio_ids:
        lines.append(f"- portfolio_ids: {', '.join(entities.portfolio_ids)}")
    if entities.expected_portfolio_count:
        lines.append(f"- expected_portfolio_count: {entities.expected_portfolio_count}")
    if entities.time_range:
        lines.append(f"- time_range: {entities.time_range}")
    if entities.topics:
        lines.append(f"- topics: {', '.join(entities.topics)}")
    if entities.proceed_with_partial_scope:
        # Shown so a later pass keeps it, and knows the missing IDs were asked for and never came.
        lines.append("- proceed_with_partial_scope: true (the RM was asked for the rest and did not answer)")
    return "\n".join(lines) or "- none specified"


def format_client_emails(contacts: dict[str, list[str]] | None, accounts: list[str]) -> str:
    """The account -> client email mapping a mailbox search may use, one line per account in scope.

    Accounts with nothing on file are listed as such, so the agent says so instead of inventing an address. An
    address stored under another key the turn resolved (for example the client id) is listed too.
    """
    contacts = contacts or {}
    ordered = list(dict.fromkeys([*accounts, *sorted(contacts)]))
    lines = [
        f"- account {account}: {', '.join(contacts[account])}"
        if contacts.get(account)
        else f"- account {account}: no email on file (never guess one)"
        for account in ordered
    ]
    return "\n".join(lines) or "- no account in scope, so no mailbox can be searched"


def format_metadata_block(
    metadata: dict[str, Any],
    contacts: dict[str, list[str]] | None = None,
    accounts: list[str] | None = None,
    *,
    include_rm_name: bool = False,
) -> str:
    """Request context as prompt text: when the turn is running, the client in scope, and the client email
    addresses on file for each account.

    The current date and time is always present so every prompt that shows this block can resolve relative periods
    ("last 30 days", "this quarter") instead of guessing. Active portfolios are left out on purpose: portfolio IDs
    come only from what the RM types, via the orchestrator's extracted entities.

    The addresses are here because they are the only ones a mailbox search may use. When `accounts` is given, the
    accounts with nothing on file are named too: saying so outright stops an address being invented for them.

    include_rm_name adds the RM's first name, for the orchestrator's greetings only.
    """
    lines = [f"- current_datetime: {current_datetime_line()}"]
    rm_first_name = str(metadata.get("first_name") or "").strip()
    if include_rm_name and rm_first_name:
        lines.append(f"- rm_first_name: {rm_first_name}")
    if metadata.get("client_id"):
        lines.append(f"- client_id: {metadata['client_id']}")
    for account, emails in sorted((contacts or {}).items()):
        if emails:
            lines.append(f"- client_email[{account}]: {', '.join(emails)}")
    missing = [account for account in (accounts or []) if not (contacts or {}).get(account)]
    if missing:
        lines.append(f"- no client email on file for: {', '.join(missing)} (never guess one)")
    return "\n".join(lines)


def format_plan(plan: ExecutionPlan | None) -> str:
    if plan is None or plan.is_empty:
        return "(no plan)"
    return "\n".join(
        f"- stage {index} / {step.agent}: {step.objective}"
        for index, stage in enumerate(plan.stages, start=1)
        for step in stage.steps
    )


def format_results_overview(results: dict[str, AgentResult], *, max_chars: int = 600) -> str:
    if not results:
        return "(nothing returned yet)"
    lines = []
    for agent, result in results.items():
        summary = " ".join(strip_source_ref_tokens(result.summary).split())
        if len(summary) > max_chars:
            summary = summary[: max_chars - 3] + "..."
        lines.append(f"- {agent} [{result.status}, attempt {result.attempt}]: {summary or '(empty)'}")
    return "\n".join(lines)


# Why a call failed, in words the sufficiency check and the final answer can pass on to the RM.
_FAILED_CALL_PHRASES = {
    TIMED_OUT: "timed out: the source took too long to respond",
    ErrorKind.RETRYABLE.value: "failed: the source is temporarily unavailable",
    CIRCUIT_OPEN: "was skipped: the source is temporarily unavailable",
}


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def format_retrieval_issues(results: dict[str, AgentResult]) -> str:
    """Every lookup that failed, with what it asked for and why in plain words; "(none)" when nothing failed.

    Built from the agent results rather than the evidence text, so it survives evidence consolidation. The
    sufficiency check reports these as data gaps instead of re-planning, and the final answer tells the RM what
    could not be retrieved and why.
    """
    lines = []
    connectors_reported: set[str] = set()
    for agent in sorted(results, key=AGENT_ORDER.index):
        result = results[agent]
        name = AGENT_DISPLAY_NAMES.get(agent, agent)
        for record in result.tool_calls:
            if record.succeeded:
                continue
            if record.error_kind == AUTH_REQUIRED:
                # One line per connector, however many calls hit it: the RM's fix is the same for all of them.
                connector = record.connector or record.tool_name
                if connector not in connectors_reported:
                    connectors_reported.add(connector)
                    lines.append(f"- {name}: CONNECTOR NOT CONNECTED - {record.error}")
                continue
            if record.error_kind == ENTITLEMENT_DENIED:
                # Kept per call, not per connector: which records were withheld is the useful part, and it
                # differs call by call. Marked distinctly so the answer never offers the Connect button here.
                asked = ", ".join(f"{key}={_clip(value, 80)}" for key, value in record.arguments.items())
                lines.append(f"- {name}: DATA NOT AVAILABLE TO THIS USER - {record.tool_name}({asked})")
                continue
            asked = ", ".join(f"{key}={_clip(value, 80)}" for key, value in record.arguments.items())
            why = _FAILED_CALL_PHRASES.get(record.error_kind or "") or (
                f"was rejected: {_clip(record.error or 'no details', 160)}"
            )
            lines.append(f"- {name}: {record.tool_name}({asked}) {why}")
        if result.error:
            how = (
                "took too long and was stopped"
                if result.terminated_reason == AGENT_TERMINATED_TIMEOUT
                else "stopped after a technical problem"
            )
            lines.append(f"- {name}: the lookup {how}; anything it did not return is unavailable")
    return "\n".join(lines) or "(none)"


def format_empty_lookups(results: dict[str, AgentResult]) -> str:
    """Every lookup that worked and found nothing, with exactly what it asked for; "(none)" when all found data.

    Deliberately separate from format_retrieval_issues: a source with no record is an answer, not a failure, and
    the two must never be written to the RM the same way. What makes it a usable answer is the scope - which IDs,
    which period - so the arguments are carried through verbatim. They are the tool's own, so they hold the dates
    the agent actually sent; a call with no date argument is itself the answer that nothing bounded the search.

    Read by the sufficiency check, so a genuinely empty source is reported as a gap with its scope instead of
    being re-fetched, and by the final answer, which tells the RM what was searched before saying nothing came back.
    """
    lines = []
    for agent in sorted(results, key=AGENT_ORDER.index):
        name = AGENT_DISPLAY_NAMES.get(agent, agent)
        for record in results[agent].tool_calls:
            if not record.no_data:
                continue
            asked = ", ".join(f"{key}={_clip(value, 80)}" for key, value in record.arguments.items())
            lines.append(f"- {name}: {record.tool_name}({asked or 'no arguments: the source applied its own defaults'})")
    return "\n".join(lines) or "(none)"


def format_refetch_instructions(instructions: list[RefetchInstruction]) -> str:
    if not instructions:
        return "(none)"
    return "\n".join(
        f"- {item.agent}: missing {item.missing_information}; guidance: {item.instruction}"
        + (f"; suggested tools: {', '.join(item.suggested_tools)}" if item.suggested_tools else "")
        for item in instructions
    )


def format_sufficiency_report(verdict: SufficiencyVerdict | None) -> str:
    if verdict is None:
        return "(no sufficiency report)"
    lines = [f"Verdict: {verdict.verdict}", f"Reasoning: {verdict.reasoning}"]
    for item in verdict.assessments:
        issues = f" - {'; '.join(item.issues)}" if item.issues else ""
        lines.append(f"Assessment {item.agent}: {'adequate' if item.adequate else 'inadequate'}{issues}")
    if verdict.grounding_issues:
        lines.append("Grounding issues (do not state these as facts): " + "; ".join(verdict.grounding_issues))
    if verdict.conflicts:
        lines.append("Conflicts (disclose both values with both markers; do not choose): " + "; ".join(verdict.conflicts))
    if verdict.guardrail_issues:
        lines.append("Guardrail issues (exclude or label as stated): " + "; ".join(verdict.guardrail_issues))
    if verdict.refetch_instructions:
        lines.append("Re-fetch instructions:\n" + format_refetch_instructions(verdict.refetch_instructions))
    if verdict.human_question is not None:
        human = verdict.human_question
        lines.append(f"Needed from RM: {human.question} (fields: {', '.join(human.missing_fields) or 'n/a'}; {human.reason})")
        if human.options:
            default = f"; assume '{human.default_option}' if unanswered" if human.default_option else ""
            lines.append(f"Offer these choices: {'; '.join(human.options)}{default}")
    if verdict.data_gaps:
        lines.append(
            "Data gaps (state each in one short plain sentence where the data would have appeared; never a section, "
            "callout or guessed content; for a procedure part the documents do not cover, one line saying they do "
            "not specify it): " + "; ".join(verdict.data_gaps)
        )
    return "\n".join(lines)


def format_hitl_records(records: list[HitlAnswer]) -> str:
    """What the RM has already settled this turn, for every prompt that runs after they settled it.

    Each line is the question and what is being used, so nothing downstream asks again or quietly works to a
    different assumption. Empty when nothing has been asked.
    """
    if not records:
        return ""
    lines = ["Already settled with the RM this turn (treat as given; do not ask again):"]
    for record in records:
        lines.append(f"- Asked: {record.question}\n  Using: {record.describe()}")
    return "\n".join(lines)
