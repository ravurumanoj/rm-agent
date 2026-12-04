"""Where a turn is checkpointed, and where a resumed turn re-enters the graph.

The graph normally starts at the orchestrator. That is why a crashed turn cannot simply be re-run from its saved
state: the orchestrator would plan again and reset `current_stage` to 0, so every stage and every tool call would
repeat. `route_entry` gives the graph a second way in, and `resume_target` decides where that is.

Checkpoints are taken at stage boundaries, never per node, for two reasons: the boundaries are exactly the points
where expensive work has just been completed and recorded in the state, and a run resumed at a boundary needs no
partial-stage bookkeeping — the interrupted stage simply runs again as a whole. A resume therefore costs at most
one stage of repeated work.

`resume_target` does double duty: it names the re-entry node, and returning None means "this is not a boundary
worth checkpointing", so the two decisions can never drift apart.
"""

from __future__ import annotations

from typing import Any

from app.constants import (
    NODE_ADMIN_DIRECT,
    NODE_FINAL_AGENT,
    NODE_ORCHESTRATOR,
    NODE_REDUCE_OUTPUTS,
    NODE_RELEASE_GATE,
    NODE_STAGE_DISPATCH,
    NODE_STAGE_JOIN,
    NODE_SUFFICIENCY,
    PARALLEL_SUFFICIENCY_AND_FINAL,
)
from app.graph.edges import (
    next_after_orchestrator,
    next_after_release_gate,
    next_after_stage_join,
    next_after_sufficiency,
)
from app.graph.state import GraphState
from app.utils.logger import logger

# Nodes a resumed run may re-enter at. Everything else either costs nothing to redo (the terminal reply nodes) or
# is not a point where the state is complete enough to resume from.
# admin_direct is listed whatever ADMIN_DIRECT_ANSWER says, and the graph always builds it, so a turn
# checkpointed on its way there is resumable by a build that has the switch the other way round. Re-entering it
# costs nothing: it only reads the agent result the checkpoint already carries.
ENTRY_NODES = (
    NODE_ORCHESTRATOR,
    NODE_STAGE_DISPATCH,
    NODE_REDUCE_OUTPUTS,
    NODE_SUFFICIENCY,
    NODE_FINAL_AGENT,
    NODE_ADMIN_DIRECT,
)
_RESUMABLE = frozenset(ENTRY_NODES)

# Which routing rule decides what follows each boundary node. Reusing the edge helpers is deliberate: resume
# routing is then the same code as normal routing, so it cannot diverge from it.
#
# Running the check and the answer in parallel changes which nodes are boundaries at all. sufficiency_check stops
# being one: on its own it is only half of a super-step, and a run re-entered there would wait at release_gate
# for a final_draft that is never going to run. The boundary before the pair is reduce_outputs, and a run
# resumed there redoes it (one consolidation) and then fans out again, which is the one safe way back in.
_NEXT_AFTER = {
    NODE_ORCHESTRATOR: next_after_orchestrator,
    NODE_STAGE_JOIN: next_after_stage_join,
    **(
        {
            NODE_REDUCE_OUTPUTS: lambda _state: NODE_REDUCE_OUTPUTS,
            NODE_RELEASE_GATE: next_after_release_gate,
        }
        if PARALLEL_SUFFICIENCY_AND_FINAL
        else {
            NODE_SUFFICIENCY: next_after_sufficiency,
            NODE_REDUCE_OUTPUTS: lambda _state: NODE_SUFFICIENCY,
        }
    ),
}


def last_node(state: GraphState) -> str:
    """Name of the node that most recently finished, from the state's own trace ("stage_join:2" -> "stage_join")."""
    trace = state.get("node_trace") or []
    return trace[-1].split(":", 1)[0] if trace else ""


def resume_target(state: GraphState) -> str | None:
    """The node a resumed run should re-enter at, or None when this state is not a checkpoint boundary.

    Never raises: a state that is not far enough along for the routing rule simply yields None, and the turn
    continues without a checkpoint.
    """
    rule = _NEXT_AFTER.get(last_node(state))
    if rule is None:
        return None
    try:
        target = rule(state)
    except Exception:
        # A boundary whose routing inputs are missing is not a usable resume point; skip it quietly.
        logger.debug("[RESUME] target_unavailable node=%s", last_node(state), exc_info=True)
        return None
    return target if target in _RESUMABLE else None


def route_entry(state: Any) -> str:
    """Conditional edge out of START: the orchestrator normally, or the recorded node for a resumed run."""
    target = (state or {}).get("resume_from") or ""
    if PARALLEL_SUFFICIENCY_AND_FINAL and target == NODE_SUFFICIENCY:
        # Checkpointed by a build that ran the pipeline sequentially, resumed by one that runs it in parallel:
        # re-entering at the check alone would wait at release_gate forever, so come in at reduce_outputs.
        logger.info("[RESUME] entry_remapped from=%s to=%s (parallel tail)", target, NODE_REDUCE_OUTPUTS)
        return NODE_REDUCE_OUTPUTS
    if target in _RESUMABLE:
        logger.info("[RESUME] entering graph node=%s stage=%s", target, (state or {}).get("current_stage", 0))
        return target
    if target:
        logger.warning("[RESUME] unknown_entry_node=%s; starting from %s", target, NODE_ORCHESTRATOR)
    return NODE_ORCHESTRATOR
