"""What each sub-agent is for, as the orchestrator sees it when routing and planning."""

from __future__ import annotations

import re

from app.constants import AGENT_ADMIN, AGENT_CLIENT_INTERACTION, AGENT_DISPLAY_NAMES, AGENT_ORDER, AGENT_PORTFOLIO
from app.schemas.agent_io import AgentResult

# A tool name is an identifier. Dropping everything else means no name an MCP server supplies can carry markup
# or a prompt block delimiter into a prompt that shows it.
_UNSAFE_TOOL_NAME = re.compile(r"[^A-Za-z0-9_.:-]")

AGENT_PURPOSES = {
    AGENT_PORTFOLIO: """\
Answers questions about specific portfolios, for each portfolio ID or aggregated across them when asked.
  Covers: performance (YTD or selected-period return, value movement); top contributors and detractors; recent \
activity summary for a reference date; transactions (buys, sells, income events, cash movements); income \
(dividends, coupons, interest); asset and geographic allocation and their changes; concentration by asset, \
sector, geography, currency and instrument.
  Needs: at least one portfolio ID.
  Never: currency or FX impact analysis (how exchange-rate moves affected value or return); investment \
recommendations, trade instructions, suitability conclusions or rebalancing advice.""",
    AGENT_CLIENT_INTERACTION: """\
Answers questions about the RM's interactions with a client, from phone meeting records, call transcripts and \
emails.
  Covers: key discussion points of the last meeting; follow-up actions with likely owners and suggested due dates; \
briefing notes before a client meeting; suggested next actions from items left unresolved since earlier \
discussions.
  Needs: the client. For briefing notes, also plan "portfolio" when the RM gave portfolio IDs.
  Never: chat or in-person meetings; sending emails, updating CRM records or creating tasks.""",
    AGENT_ADMIN: """\
Answers any work question the firm's internal documents can answer, by searching its approved onboarding, \
recertification, policy, procedure, guideline, system and how-to documents. Answers come with step-by-step \
instructions and citations to the documents.
  Covers: policies and procedures (steps, required documents, approvals, exceptions, thresholds, timelines, \
responsible teams); the account lifecycle - opening, onboarding, closing, transfer, dormancy, reactivation, \
blocking - and the documents and approvals each one needs by client or account type; recertification and \
periodic review; KYC, AML and compliance procedures (what to do, not decisions); internal systems, platforms, \
tools, reports, dashboards and data cubes: what one is, what it is for, how to use it, how to get access, and \
how to resolve an error or an issue in it; support and escalation: how to raise a ticket or a request, where it \
goes, who owns it, what happens next and the expected turnaround; internal forms and templates; the firm's own \
terms and abbreviations; who to contact for what.
  Covers too: which documents and forms an onboarding or a review needs, mandatory and optional, by client or \
entity type (individual, corporate, investment vehicle, trust, fund, external wealth manager end-client, PEP) \
and by country of incorporation, residence, nationality or booking centre, including restricted and exit \
markets; evidence rules - source of wealth and funds, proof of address, accredited investor status, UBO \
identification and its exemptions, dual nationality, US person status, name screening, e-signature; whether a \
change (structure, directors, name, net worth, country of registration, beneficiaries, a death) is a trigger \
event needing a targeted file update or a full recertification, and the documents each needs; comparing the \
requirements of two client or account types; and, inside a system, how to raise and progress a case, check its \
status, owner and risk rating, file a contact report, upload a form, and who may act for whom.
  Needs: no client data. Never ask for a client, account or portfolio for this agent.
  Plan it whenever a work-related question could be answered by an internal document - including when the RM \
writes in shorthand, names a system, product, form, team or term you do not recognise, describes a problem \
instead of naming a document, or asks something vague or in one or two words ("cube?", "acc closing", "raised a \
ticket, no reply"). An unfamiliar term is a reason to search the documents, never a reason to decline or to ask \
the RM what they mean. A short follow-up to a portfolio or client question earlier in the conversation is \
not one of these: it stays with that topic.
  A question about what the documents require, permit or restrict for a described client, entity, market or \
role - "can we onboard ...", "is X allowed", "is an exemption or an exceptional approval available", "who can \
endorse" - is a policy lookup, not a compliance decision: plan it here.
  Never: approving, signing off or deciding a named client's case.""",
}

assert set(AGENT_PURPOSES) == set(AGENT_ORDER), "AGENT_PURPOSES must describe every agent"


def format_agent_catalog() -> str:
    """List the available agents with their purpose, in routing order."""
    return "\n".join(
        f'- "{agent}" ({AGENT_DISPLAY_NAMES[agent]}): {AGENT_PURPOSES[agent]}' for agent in AGENT_ORDER
    )


def format_agent_capabilities(results: dict[str, AgentResult]) -> str:
    """Every agent in one line, with the tools the ones that already ran could call.

    The purpose line is the first line of the agent's catalog entry above, so there is never a second copy to drift
    from it. Tool names come from the agents' own results, never from the turn's raw MCP payload, and only
    identifier characters survive: they are text an external server supplied.

    Read by the sufficiency check, so it can tell "the agent had a tool for this and did not use it" (worth another
    round) from "no agent has a tool for this" (a data gap the answer must state, not a reason to retry).
    """
    lines: list[str] = []
    for agent in AGENT_ORDER:
        lines.append(f'- "{agent}" ({AGENT_DISPLAY_NAMES[agent]}): {AGENT_PURPOSES[agent].splitlines()[0]}')
        lines.append(f"  {_tools_line(agent, results.get(agent))}")
    return "\n".join(lines)


def _tools_line(agent: str, result: AgentResult | None) -> str:
    """What the agent could call, or why there is nothing to list."""
    if result is None:
        return "(did not run this turn, so its tools are not listed)"
    if agent == AGENT_ADMIN:
        return "(one call to the firm's knowledge assistant; it has no tool list)"
    names = [cleaned for name in result.available_tools if (cleaned := _UNSAFE_TOOL_NAME.sub("", name)[:60])]
    return f"Tools it could call: {', '.join(names)}" if names else "(no tools were available to it)"
