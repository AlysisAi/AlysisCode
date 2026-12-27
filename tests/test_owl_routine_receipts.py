"""An owl's change to one of its automations: the host's receipt confirms it."""

from __future__ import annotations

import pytest

from alysis_code.person_request import (
    grant_scope,
    owl_host_action,
    owl_host_action_by_request,
    own_computer_grant,
)
from tests.test_owl_email_receipts import (
    GRANT,
    HOST_STARTED,
    _mail_tool,
    _receipts,
    _turn_end,
)

RECEIPT = {"owlHostAction": {"kind": "routineStep"}}
CHANGES = [
    ("trigger", {"action": "update", "trigger_id": "a1", "filter": {"contains": "παραγγελία"}}),
    ("trigger", {"action": "pause", "trigger_id": "a1"}),
    ("trigger", {"action": "resume", "trigger_id": "a1"}),
    ("trigger", {"action": "run_now", "trigger_id": "a1"}),
    ("trigger", {"action": "create", "when": "app_event", "name": "Neue Rechnungen"}),
    ("delete_trigger", {"trigger_id": "a1"}),
]


def _automations(tool, structured, **where):
    return _mail_tool(tool, structured, **{"server": "agents", **where})


@pytest.mark.parametrize(("tool", "arguments"), CHANGES)
def test_the_hosts_receipt_confirms_a_change(tmp_path, tool, arguments):
    listed = _automations(tool, RECEIPT, up_front=False)
    assert _receipts(tmp_path, listed, arguments) == ["routineStep"]
    # A tool the turn doesn't list runs through the server's own call-through tool.
    through = _automations("use_tool", RECEIPT)
    called = {"name": tool, "arguments": arguments}
    assert _receipts(tmp_path, through, called) == ["routineStep"]
    assert _receipts(tmp_path, listed, arguments, grant=HOST_STARTED) == ["routineStep"]
    assert _receipts(tmp_path, _automations(tool, None), arguments) == [None]


@pytest.mark.parametrize(
    ("receipt", "where", "grant"),
    [
        ({"owlHostAction": {"kind": "memory"}}, {}, GRANT),
        (RECEIPT, {"host": False}, GRANT),
        (RECEIPT, {"server": "agents-2"}, GRANT),
        (RECEIPT, {}, own_computer_grant({"owlHostActions": ["data", "email"]})),
        (RECEIPT, {}, None),
    ],
)
def test_nothing_else_confirms_a_change(tmp_path, receipt, where, grant):
    tool, arguments = CHANGES[0]
    listed = _automations(tool, receipt, **where)
    assert _receipts(tmp_path, listed, arguments, grant=grant) == [None]


@pytest.mark.parametrize(("tool", "arguments"), CHANGES)
def test_a_receipt_never_stands_for_the_persons_approval(tool, arguments):
    for grant in (GRANT, HOST_STARTED):
        with grant_scope(grant):
            assert not owl_host_action_by_request("agents", tool, arguments)


@pytest.mark.parametrize("action", [None, "", "undo", ["update"], {"action": "update"}, 1])
def test_an_action_the_tool_does_not_have_is_none(action):
    call = {"action": action, "trigger_id": "a1"}
    assert owl_host_action(GRANT, "agents", "trigger", call) is None
    through = {"name": "trigger", "arguments": call}
    assert owl_host_action(GRANT, "agents", "use_tool", through) is None
    assert owl_host_action(GRANT, "agents", "use_tool", {"name": "trigger", "arguments": 1}) is None


def test_a_confirmed_change_keeps_the_owls_reply():
    assert _turn_end("trigger", {"kind": "routineStep"})["type"] == "turn.done"
    assert _turn_end("trigger", None)["type"] != "turn.done"
