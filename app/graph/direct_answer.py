"""When one agent's own answer is already the turn's answer, so the tail of the graph can be skipped.

Today that is the administrative agent and nothing else: it makes a single call to the firm's knowledge
assistant, which returns a written, cited answer to the RM's own question. The switch is ADMIN_DIRECT_ANSWER
(app/constants.py), which carries the reasoning; this module holds the two conditions that go with it and
nothing more, so the routing edge (app/graph/edges.py), the progress estimate (app/graph/progress.py) and the
node itself (app/graph/nodes/answer_nodes.py) all decide from the same rule and cannot drift apart.

Both conditions include the switch, so a caller never has to test it separately and can never forget to.

Deliberately dependency-free beyond the constants: no graph, no services, no I/O, so it can be imported from
anywhere in the turn without a cycle.
"""

from __future__ import annotations

from typing import Any

from app.constants import ADMIN_DIRECT_ANSWER, AGENT_ADMIN, AGENT_STATUS_OK


def is_admin_direct_plan(plan: Any) -> bool:
    """True when the switch is on and the plan is the administrative agent alone.

    Read from the plan rather than from the intent, because the plan is what the turn actually ran: a single
    step for one agent is a single-intent turn, and as soon as a second agent is planned - in the same stage
    or a later one - the answers have to be merged, which only the final agent can do.
    """
    if not ADMIN_DIRECT_ANSWER or plan is None:
        return False
    try:
        return list(plan.agents) == [AGENT_ADMIN]
    except Exception:  # anything that is not a plan is simply not a direct answer
        return False


def is_admin_direct_ready(state: Any) -> bool:
    """True when that plan also produced an answer worth delivering as it stands.

    The assistant's answer is taken as written, so there has to be one: a run that failed, timed out, hit the
    open circuit or came back empty goes the normal way instead, where the check and the final agent can tell
    the RM what is missing. A single-call agent has no middle ground - its status is ok only when the one call
    succeeded and returned content.
    """
    if not isinstance(state, dict) or not is_admin_direct_plan(state.get("plan")):
        return False
    result = (state.get("agent_results") or {}).get(AGENT_ADMIN)
    return result is not None and result.status == AGENT_STATUS_OK and bool(result.summary.strip())
