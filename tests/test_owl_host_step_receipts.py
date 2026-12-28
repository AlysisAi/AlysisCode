"""What an owl did on the host's own agents server is known by the host's receipt, whoever started
the turn: the person's message or a routine's own run."""

from __future__ import annotations

import json

import pytest
from test_owl_email_receipts import STEPS as MAIL_STEPS
from test_owl_email_receipts import _mail_tool, _receipts

from alysis_code.acp.owl_text import ROUTINE_QUIET
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.person_request import (
    every_turn_grant,
    grant_scope,
    owl_host_action_by_request,
    own_computer_grant,
)

ASKED = own_computer_grant({"owlHostActions": ["agents", "data", "email"]})
UNATTENDED = every_turn_grant(
    {"agents": ["check_back", "wait_until", "memory_log"]}, ["agents", "data", "email"]
)
TURNS = pytest.mark.parametrize(
    "grant", [ASKED, UNATTENDED, UNATTENDED.merged(ASKED)], ids=["asked", "routine", "both"]
)
AGENT_STEPS = [
    ("trigger", {"action": "pause", "id": "r1"}, "routineStep"),
    ("trigger", {"action": "update", "id": "r1", "at": "08:30"}, "routineStep"),
    ("trigger", {"action": "create", "when": "webhook", "name": "Παραγγελίες"}, "routineStep"),
    ("delete_trigger", {"id": "r1"}, "routineStep"),
    ("app_settings", {"action": "set", "setting": "theme", "value": "dark"}, "settingsStep"),
    ("check_back", {"in_minutes": 120, "reason": "Δες αν ήρθε απάντηση"}, "ownStep"),
    ("wait_until", {"until": "18:00"}, "ownStep"),
    ("board_add", {"title": "Αγορά εισιτηρίων"}, "hostStep"),
]
ANSWER = "Έγινε. Η ρουτίνα σταμάτησε και θα ξαναδώ το θέμα σε δύο ώρες."


def _agents_tool(tool, kind, **changes):
    receipt = {"owlHostAction": {"kind": kind}} if kind else None
    return _mail_tool(tool, receipt, **{"server": "agents", **changes})


@TURNS
@pytest.mark.parametrize(("tool", "arguments", "kind"), AGENT_STEPS)
def test_the_agents_servers_receipt_confirms_its_step(tmp_path, tool, arguments, kind, grant):
    assert _receipts(tmp_path, _agents_tool(tool, kind), arguments, grant=grant) == [kind]


@TURNS
def test_a_look_the_agents_server_did_is_something_the_owl_saw(tmp_path, grant):
    tool = _agents_tool("research_search", "hostRead")
    assert _receipts(tmp_path, tool, {"query": "δρομολόγια"}, grant=grant) == ["read"]


@TURNS
@pytest.mark.parametrize(
    ("tool", "kind", "said"),
    [("data_sql", "hostRead", "read"), ("data_export", "hostStep", "hostStep")],
)
def test_the_data_servers_receipt_confirms_its_step(tmp_path, tool, kind, said, grant):
    data = _agents_tool(tool, kind, server="data")
    assert _receipts(tmp_path, data, {"sql": "SELECT 'Αθήνα'"}, grant=grant) == [said]


@pytest.mark.parametrize(
    ("changes", "grant"),
    [
        ({"host": False}, ASKED),
        ({"server": "agents-2"}, ASKED),
        ({"server": "email"}, ASKED),
        ({}, None),
        ({}, own_computer_grant({"owlHostActions": ["data"]})),
    ],
)
def test_only_the_hosts_own_agents_server_confirms_a_step(tmp_path, changes, grant):
    tool = _agents_tool("trigger", "routineStep", **changes)
    found = _receipts(tmp_path, tool, {"action": "pause", "id": "r1"}, grant=grant)
    assert found == [None]


def test_a_step_without_the_hosts_receipt_is_not_confirmed(tmp_path):
    for kind in (None, "somethingElse"):
        tool = _agents_tool("trigger", kind)
        assert _receipts(tmp_path, tool, {"action": "pause", "id": "r1"}) == [None]


@pytest.mark.parametrize(("tool", "kind", "arguments"), MAIL_STEPS)
def test_a_routines_own_run_reads_the_mail_receipt(tmp_path, tool, kind, arguments):
    receipt = {"owlHostAction": {"kind": kind}}
    assert _receipts(tmp_path, _mail_tool(tool, receipt), arguments, grant=UNATTENDED) == [kind]


def test_a_routines_own_run_reads_the_memory_and_schedule_receipts(tmp_path):
    memory = _agents_tool("memory_update", "memory")
    note = {"action": "append", "text": "Προτιμά πρωινά ραντεβού"}
    assert _receipts(tmp_path, memory, note, grant=UNATTENDED) == ["memory"]
    schedule = {"kind": "schedule", "id": "r2", "name": "Βραδινή", "nextRun": "21:00"}
    trigger = _mail_tool("trigger", {"owlHostAction": schedule}, server="agents")
    create = {"action": "create", "when": "schedule", "at": "21:00"}
    assert _receipts(tmp_path, trigger, create, grant=UNATTENDED) == ["schedule"]


def test_a_receipt_never_becomes_permission_in_a_routines_own_run():
    with grant_scope(UNATTENDED):
        assert not owl_host_action_by_request("agents", "memory_update", {"action": "append"})
        assert not owl_host_action_by_request(
            "agents", "trigger", {"action": "create", "when": "schedule"}
        )


def _end(kind, answer, *, routine):
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True, routine=routine)
    turn.start_step({"call_id": "step", "name": "mcp__agents__x", "mcp_tool": "mcp__agents__x"})
    if kind:
        turn.host_receipts["step"] = {"kind": kind}
    turn.finish_step({"call_id": "step", "success": True})
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    return turn, json.loads(json.dumps(frames[-1]["event"]))


@pytest.mark.parametrize("routine", [False, True])
@pytest.mark.parametrize("kind", ["routineStep", "settingsStep", "ownStep", "hostStep"])
def test_a_confirmed_step_keeps_the_owls_reply(kind, routine):
    _, end = _end(kind, ANSWER, routine=routine)
    assert (end["type"], end["summary"]) == ("turn.done", ANSWER)
    _, end = _end(None, ANSWER, routine=routine)
    assert end["type"] == "turn.blocked"


@pytest.mark.parametrize("kind", ["memory", "memoryRemoval", "ownStep"])
def test_a_quiet_run_may_keep_its_own_notes(kind):
    turn, end = _end(kind, ROUTINE_QUIET, routine=True)
    assert end["type"] == "turn.done"
    assert turn.routine_quiet
