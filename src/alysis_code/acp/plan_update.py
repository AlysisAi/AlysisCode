"""The engine's plan as ACP's standard ``plan`` session update.

ACP sends an agent's plan as ``session/update`` with ``sessionUpdate: "plan"`` and the complete
list of entries (``content``, ``priority``, ``status``), which the client shows in place of the
previous one. It needs no client capability, so an ACP host gets the plan without an Alysis
extension.

- The statuses ``pending``, ``in_progress`` and ``completed`` are the same in both.
- A ``cancelled`` step is left out: ACP has no such status, and the full list without it is the
  plan as it stands.
- ACP requires a priority and the engine has none, so every entry is ``medium``.
- The requirements the model recorded from the user's messages are not steps. They go under
  ``_meta.alysis.constraints`` with their ids, which a host that does not know them ignores.
"""

from __future__ import annotations

from typing import Any

from ..agent.plan_state import PlanState, PlanStatus

ACP_PLAN_PRIORITY = "medium"


def acp_plan_update(payload: Any) -> dict[str, Any] | None:
    """The ``plan`` update for a ``plan_updated`` payload, or None when it is not a valid plan."""
    state = PlanState.from_payload(payload)
    if state is None:
        return None
    return {
        "sessionUpdate": "plan",
        "entries": [
            {"content": item.text, "priority": ACP_PLAN_PRIORITY, "status": item.status.value}
            for item in state.items
            if item.status is not PlanStatus.CANCELLED
        ],
        "_meta": {
            "alysis": {
                "revision": state.revision,
                "constraints": [{"id": item.id, "text": item.text} for item in state.constraints],
            }
        },
    }
