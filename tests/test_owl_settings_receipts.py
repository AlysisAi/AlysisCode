"""An owl's change in the app's settings: the host's receipt confirms it, and looking one up is a read."""

from __future__ import annotations

import pytest

from alysis_code.person_request import own_computer_grant
from tests.test_owl_email_receipts import (
    GRANT,
    HOST_STARTED,
    _mail_tool,
    _receipts,
    _turn_end,
)

RECEIPT = {"owlHostAction": {"kind": "settingsStep"}}
CHANGES = [
    {"action": "set", "id": "bots.askAgain", "value": '{"action":"email/EMAIL_SEND_MESSAGE"}'},
    {"action": "set_theme", "theme": "{}"},
    {"action": "show_card", "card": "γλώσσα"},
]


def _settings(structured, **where):
    return _mail_tool("app_settings", structured, **{"server": "agents", **where})


@pytest.mark.parametrize("arguments", CHANGES)
def test_the_hosts_receipt_confirms_a_change(tmp_path, arguments):
    for grant in (GRANT, HOST_STARTED):
        changed = _settings(RECEIPT, up_front=False)
        assert _receipts(tmp_path, changed, arguments, grant=grant) == ["settingsStep"]


@pytest.mark.parametrize("action", ["find", "get", "places", "theme", "theme_history"])
def test_looking_a_setting_up_is_a_read(tmp_path, action):
    assert _receipts(tmp_path, _settings(None), {"action": action}) == ["read"]


@pytest.mark.parametrize(
    ("structured", "where", "grant"),
    [
        (None, {}, GRANT),
        ({"owlHostAction": {"kind": "memory"}}, {}, GRANT),
        (RECEIPT, {"host": False}, GRANT),
        (RECEIPT, {"server": "agents-2"}, GRANT),
        (RECEIPT, {}, own_computer_grant({"owlHostActions": ["data", "email"]})),
        (RECEIPT, {}, None),
    ],
)
def test_nothing_else_confirms_a_change(tmp_path, structured, where, grant):
    tool = _settings(structured, **where)
    assert _receipts(tmp_path, tool, CHANGES[0], grant=grant) == [None]


def test_a_confirmed_change_keeps_the_owls_reply():
    assert _turn_end("app_settings", {"kind": "settingsStep"})["type"] == "turn.done"
    assert _turn_end("app_settings", None)["type"] != "turn.done"
