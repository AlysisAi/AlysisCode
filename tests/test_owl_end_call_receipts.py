"""An owl hanging up its person's live call: only the host's own receipt confirms it."""

from __future__ import annotations

import pytest

from alysis_code.person_request import own_computer_grant
from tests.test_owl_email_receipts import GRANT, _mail_tool, _receipts, _turn_end

RECEIPT = {"owlHostAction": {"kind": "callEnded"}}


def _end_call(structured, *, tool="end_call", **where):
    return _mail_tool(tool, structured, **{"server": "agents", **where})


def test_the_hosts_receipt_confirms_it_directly_or_through_the_call_through(tmp_path):
    through = {"name": "end_call", "arguments": {}}
    assert _receipts(tmp_path, _end_call(RECEIPT, up_front=False), {}) == ["callEnded"]
    assert _receipts(tmp_path, _end_call(RECEIPT, tool="use_tool"), through) == ["callEnded"]


@pytest.mark.parametrize(
    ("structured", "where", "grant"),
    [
        (None, {}, GRANT),
        ({"owlHostAction": {"kind": "meetingStep"}}, {}, GRANT),
        (RECEIPT, {"host": False}, GRANT),
        (RECEIPT, {"server": "agents-2"}, GRANT),
        (RECEIPT, {}, own_computer_grant({"owlHostActions": ["data", "email"]})),
        (RECEIPT, {}, None),
    ],
)
def test_nothing_else_confirms_it(tmp_path, structured, where, grant):
    assert _receipts(tmp_path, _end_call(structured, **where), {}, grant=grant) == [None]


def test_a_confirmed_hang_up_keeps_the_owls_goodbye():
    assert _turn_end("end_call", {"kind": "callEnded"})["type"] == "turn.done"
    assert _turn_end("end_call", None)["type"] != "turn.done"
