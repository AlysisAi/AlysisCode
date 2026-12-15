from __future__ import annotations

import json

from alysis_code.acp.plan_update import acp_plan_update
from alysis_code.agent.plan_state import PlanState, apply_update

PLAN = apply_update(
    PlanState(),
    {
        "items": [
            {"text": "Διάβασε τον αναλυτή ημερομηνιών", "status": "completed"},
            {"text": "Διόρθωσε το σφάλμα ζώνης ώρας", "status": "in_progress"},
            {"text": "把结果另存为表格"},
            {"text": "Μετονόμασε το module", "status": "cancelled"},
        ],
        "constraints": ["Μην αλλάξεις το δημόσιο API"],
    },
)


def test_the_plan_is_sent_as_acps_standard_plan_update():
    update = acp_plan_update(PLAN.host_payload(source="model"))

    assert update == {
        "sessionUpdate": "plan",
        "entries": [
            {
                "content": "Διάβασε τον αναλυτή ημερομηνιών",
                "priority": "medium",
                "status": "completed",
            },
            {
                "content": "Διόρθωσε το σφάλμα ζώνης ώρας",
                "priority": "medium",
                "status": "in_progress",
            },
            {"content": "把结果另存为表格", "priority": "medium", "status": "pending"},
        ],
        "_meta": {
            "alysis": {
                "revision": 1,
                "constraints": [{"id": "c1", "text": "Μην αλλάξεις το δημόσιο API"}],
            }
        },
    }
    # Every status ACP is sent is one it defines.
    assert {entry["status"] for entry in update["entries"]} <= {
        "pending",
        "in_progress",
        "completed",
    }
    assert "Μην αλλάξεις" in json.dumps(update, ensure_ascii=False)


def test_a_cleared_plan_is_an_empty_list_that_replaces_the_old_one():
    cleared = apply_update(PLAN, {"items": [], "remove_constraints": ["c1"]})

    update = acp_plan_update(cleared.host_payload(source="model"))

    assert update["entries"] == []
    assert update["_meta"]["alysis"]["constraints"] == []


def test_a_payload_that_is_not_a_plan_sends_nothing():
    assert acp_plan_update({"revision": "one"}) is None
    assert acp_plan_update(None) is None
