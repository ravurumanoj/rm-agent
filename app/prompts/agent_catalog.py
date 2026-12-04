"""What each sub-agent is for, as the orchestrator sees it when routing and planning."""

from __future__ import annotations

from app.constants import AGENT_ADMIN, AGENT_CLIENT_INTERACTION, AGENT_DISPLAY_NAMES, AGENT_ORDER, AGENT_PORTFOLIO

AGENT_PURPOSES = {
    AGENT_PORTFOLIO: """\
Answers questions about specific portfolios, for each portfolio ID or aggregated across them when asked.
  Covers: performance (YTD or selected-period return, value movement); top contributors and detractors; recent \
activity summary for a reference date; transactions (buys, sells, income events, cash movements); income \
(dividends, coupons, interest); asset and geographic allocation and their changes; currency/FX impact; \
concentration by asset, sector, geography, currency and instrument.
  Needs: at least one portfolio ID.
  Never: investment recommendations, trade instructions, suitability conclusions or rebalancing advice.""",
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
  Needs: no client data. Never ask for a client, account or portfolio for this agent.
  Plan it whenever a work-related question could be answered by an internal document - including when the RM \
writes in shorthand, names a system, product, form, team or term you do not recognise, describes a problem \
instead of naming a document, or asks something vague or in one or two words ("cube?", "acc closing", "raised a \
ticket, no reply"). An unfamiliar term is a reason to search the documents, never a reason to decline or to ask \
the RM what they mean.
  Never: KYC, risk, AML or sanctions approvals or any other compliance decision on a specific case.""",
}

assert set(AGENT_PURPOSES) == set(AGENT_ORDER), "AGENT_PURPOSES must describe every agent"


def format_agent_catalog() -> str:
    """List the available agents with their purpose, in routing order."""
    return "\n".join(
        f'- "{agent}" ({AGENT_DISPLAY_NAMES[agent]}): {AGENT_PURPOSES[agent]}' for agent in AGENT_ORDER
    )
