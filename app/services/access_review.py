"""When a data source refuses some of what was asked for, go back to the RM before carrying on.

A source asked for several accounts can answer in three ways: everything, nothing, or some of them plus its own
report of the rest (`accessValidation.invalidAccountIds`). The middle case used to pass silently into the
model's context as one more line of JSON, so the answer could quietly cover fewer accounts than the RM asked
about. Both refusal cases now stop and ask.

Wired into the portfolio agent's ReAct loop as the `on_tool_results` hook, which runs on each step's results
before anything condenses them.

Not to be confused with a connector that is not connected: that is a login problem the RM fixes with a button,
and it is handled in app/components/react/tool_executor.py. This module is about data the RM may not see.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.agents.clarifier import ClarifierAgent
from app.components.react.models import ToolCallRecord
from app.components.resilience import AUTH_REQUIRED, ENTITLEMENT_DENIED
from app.constants import INVALID_ACCOUNT_IDS_KEY
from app.schemas.hitl import ClarificationDraft, HitlAnswer
from app.services.hitl import ask
from app.utils.humanize import join_items
from app.utils.logger import logger

# Words a source uses when it is refusing data the RM may not see, rather than failing. A connector that is not
# connected never reaches here: that is classified as auth_required long before this.
_REFUSAL_HINTS = (
    "accessvalidation", "not entitled", "entitlement", "not authorised", "not authorized",
    "access denied", "no access", "forbidden",
)

KIND_PARTIAL = "partial"
KIND_TOTAL = "total"

_CARRY_ON = "Carry on with the accounts I could read"
_NEW_IDS = "Let me give you different account IDs"
_STOP = "Stop this request"


@dataclass(frozen=True)
class AccessIssue:
    """What the source refused, and on which of this step's calls."""

    kind: str  # partial: some records came back. total: none did.
    invalid_ids: list[str]
    reports: list[dict[str, Any]]  # the sources' own accessValidation objects, passed to the clarifier whole
    positions: list[int]  # index in the step's results, so the answer is attached to the right observation


def _invalid_ids(report: dict[str, Any] | None) -> list[str]:
    value = (report or {}).get(INVALID_ACCOUNT_IDS_KEY)
    return [str(item) for item in value if str(item).strip()] if isinstance(value, list) else []


def _looks_refused(record: ToolCallRecord) -> bool:
    """A failure that is the source saying no, rather than the source being broken or disconnected.

    Normally the transport has already classified it (app/tools/mcp/transport.py). The wording check stays as a
    second chance for a source that reports a refusal some way we have not seen before.
    """
    if record.error_kind == AUTH_REQUIRED:
        return False  # not connected: the RM fixes that with the Connect button, not by answering a question
    if record.error_kind == ENTITLEMENT_DENIED:
        return True
    text = (record.error or "").lower()
    return any(hint in text for hint in _REFUSAL_HINTS)


def find_access_issue(executed: list[Any]) -> AccessIssue | None:
    """What this step's results say was refused, or None when nothing was."""
    records = [(index, item.record) for index, item in enumerate(executed) if item.record is not None]
    if not records:
        return None

    invalid: list[str] = []
    reports: list[dict[str, Any]] = []
    positions: list[int] = []
    for index, record in records:
        report = record.output.access_validation if record.output is not None else None
        ids = _invalid_ids(report)
        if ids:
            invalid.extend(item for item in ids if item not in invalid)
            reports.append(report or {})
            positions.append(index)
    if invalid:
        return AccessIssue(kind=KIND_PARTIAL, invalid_ids=invalid, reports=reports, positions=positions)

    # Nothing came back at all and the source said no rather than failing: the same question, harder.
    refused = [index for index, record in records if record.output is None and _looks_refused(record)]
    if refused and len(refused) == len(records):
        return AccessIssue(kind=KIND_TOTAL, invalid_ids=[], reports=[], positions=refused)
    return None


def _situation(issue: AccessIssue, executed: list[Any]) -> str:
    """What the clarifier is told. The source's report goes in whole, not summarised."""
    if issue.kind == KIND_PARTIAL:
        lines = [
            f"A portfolio lookup returned data for some accounts but not all. {len(issue.invalid_ids)} "
            f"account(s) could not be accessed: {join_items(issue.invalid_ids)}.",
            "The source reported this:",
            *(json.dumps(report, ensure_ascii=False, default=str)[:1000] for report in issue.reports),
        ]
    else:
        errors = [
            (executed[index].record.error or "")[:300] for index in issue.positions if executed[index].record
        ]
        lines = [
            "A portfolio lookup returned no data at all: the source refused every account that was asked for.",
            "The source reported this:",
            *errors,
        ]
    return "\n".join(line for line in lines if line.strip())


def _fallback(issue: AccessIssue) -> ClarificationDraft:
    """A plain question, used when the clarifier cannot write one. Never leaves the RM without a choice."""
    if issue.kind == KIND_PARTIAL:
        listed = join_items(issue.invalid_ids)
        return ClarificationDraft(
            question=(
                f"I could not access {listed}, so I only have data for the other accounts. "
                "How would you like to go on?"
            ),
            options=[_CARRY_ON, _NEW_IDS, _STOP],
            default_option=_CARRY_ON,
        )
    return ClarificationDraft(
        question="I could not access any of the accounts you asked about, so I have no data to work from. "
                 "Would you like to send different account IDs?",
        options=[_NEW_IDS, _STOP],
        default_option="",
    )


def _resolution(issue: AccessIssue, answer: HitlAnswer) -> str:
    """The line appended to the observation, written so the agent's next step acts on it without guessing."""
    decided = answer.value or "no answer"
    lines = [f"RM DECISION: {decided}"]
    if answer.text and answer.text != answer.value:
        lines.append(f"In the RM's words: {answer.text}")
    if issue.invalid_ids:
        lines.append(
            f"Do not call this tool again for {join_items(issue.invalid_ids)} unless the RM has just supplied "
            "replacement IDs above. Report the accounts you could not read under \"Not found:\"."
        )
    else:
        lines.append(
            "Report under \"Not found:\" that none of the requested accounts could be read, and why, unless "
            "the RM has just supplied replacement IDs above."
        )
    return "\n".join(lines)


def make_reviewer(collected: list[HitlAnswer]) -> Callable[[list[Any]], Awaitable[list[Any]]]:
    """The on_tool_results hook for one agent run; answers are appended to `collected` for the AgentResult.

    The RM is asked at most once per run: the same refusal comes back on every retry, and asking again each
    time would be noise.
    """
    asked = False

    async def review(executed: list[Any]) -> list[Any]:
        nonlocal asked
        if asked:
            return executed
        issue = find_access_issue(executed)
        if issue is None:
            return executed

        asked = True
        logger.info("[ACCESS] refused kind=%s invalid_ids=%s calls=%s", issue.kind, issue.invalid_ids,
                    len(issue.positions))
        fallback = _fallback(issue)
        draft = await ClarifierAgent().draft(_situation(issue, executed), fallback=fallback)
        answer = await ask(draft.to_request())
        collected.append(answer)

        resolution = _resolution(issue, answer)
        for index in issue.positions:
            executed[index].observation = f"{executed[index].observation}\n\n{resolution}"
        return executed

    return review
