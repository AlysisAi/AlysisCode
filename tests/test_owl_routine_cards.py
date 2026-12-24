"""A person sees what changes in an owl's routine before allowing it."""

import json

import pytest

from alysis_code.acp.owl_decisions import approval_card

HOST = {"mcp_server_id": "agents", "host_mcp_tool": "trigger"}


def _card(arguments, **metadata):
    return approval_card(
        {"metadata": {**HOST, **metadata}},
        {"rawInput": arguments},
        owl_names={"owl-2": "Βασίλης"},
    )


@pytest.mark.parametrize(
    ("arguments", "title", "details"),
    [
        (
            {
                "action": "update",
                "filter": {"subject_contains": "τιμολόγιο"},
                "event_config": {"senders": "anyone"},
            },
            "Change this routine?",
            {"Subject": "τιμολόγιο", "Senders": "anyone"},
        ),
        (
            {"action": "update", "filter": {}, "event_config": {"senders": "known"}},
            "Change this routine?",
            {"Filter": "none", "Senders": "known"},
        ),
        (
            {"action": "update", "filter": {"subject_contains": " "}},
            "Change this routine?",
            {"Filter": "none"},
        ),
        (
            {
                "action": "update",
                "schedule": {"type": "weekly", "time": "09:00", "weekdays": ["monday", "friday"]},
            },
            "Change this routine?",
            {"When": "weekly, 09:00, monday, friday"},
        ),
        (
            {"action": "update", "schedule": {"type": "interval", "every_minutes": 30}},
            "Change this routine?",
            {"When": "interval, every minutes 30"},
        ),
        (
            {
                "action": "create",
                "when": "app_event",
                "app": "github",
                "name": "新しい課題",
                "instructions": "要約してください。",
                "for_bot_id": "owl-2",
            },
            "Create this routine?",
            {"Name": "新しい課題", "Owl": "Βασίλης", "App": "github", "Task": "要約してください。"},
        ),
        (
            {
                "action": "create",
                "when": "limit_reset",
                "engine": "claude",
                "repeat": "every_reset",
            },
            "Create this routine?",
            {"When": "limit reset", "Engine": "claude", "Repeat": "every reset"},
        ),
        (
            {"action": "update", "filter": {"from": "", "subject_contains": "Rechnung"}},
            "Change this routine?",
            {"Subject": "Rechnung"},
        ),
        (
            {
                "action": "create",
                "when": "app_event",
                "app": "gmail",
                "event": "NEW_MAIL",
                "account": "δουλειά",
                "name": "",
                "schedule": {},
                "timeout_minutes": None,
            },
            "Create this routine?",
            {"App": "gmail", "Event": "NEW_MAIL", "Account": "δουλειά"},
        ),
        (
            {"action": "update", "when": "webhook", "webhook_payload_filter": None, "name": ""},
            "Change this routine?",
            {"Name": "—", "Webhook payload filter": "none"},
        ),
        (
            {"action": "update", "webhook_payload_filter": {"action": "opened"}, "run_on": "box"},
            "Change this routine?",
            {"Webhook payload filter": "Action: opened", "Run on": "cloud computer"},
        ),
        (
            {"action": "update", "for_bot_id": "owl-9", "same_conversation": False},
            "Change this routine?",
            {"Owl": "another owl", "Same conversation": "no"},
        ),
        ({"action": "pause"}, "Pause this routine?", {}),
        ({"action": "resume"}, "Turn this routine back on?", {}),
        ({"action": "run_now"}, "Run this routine now?", {}),
    ],
)
def test_a_routine_card_says_what_changes(arguments, title, details):
    arguments = {**arguments, "trigger_id": "internal-routine"}
    card = _card(arguments)
    assert card["title"] == title
    assert {row["label"]: row["value"] for row in card["details"]} == details
    assert "internal-routine" not in card["title"] + str(card["details"])
    assert card["raw"]["operationId"].startswith("routine")
    assert json.loads(card["raw"]["request"]) == arguments


@pytest.mark.parametrize(
    "value", ["ναι", "", 45, True, False, None, ["issues"], [], {"status": "παλιό"}, {}, {"a": ""}]
)
@pytest.mark.parametrize(
    "field",
    [
        "name",
        "instructions",
        "schedule",
        "webhook_event_types",
        "webhook_payload_filter",
        "filter",
        "event_config",
        "run_on",
        "timeout_minutes",
        "clear_timeout",
        "same_conversation",
        "app",
        "account",
        "for_bot_id",
        "a_field_of_a_later_app",
    ],
)
def test_every_field_a_change_sends_has_a_row(field, value):
    # A change to one field alone never gives a card that names nothing, whatever the field.
    details = _card({"action": "update", "trigger_id": "routine", field: value})["details"]
    assert details
    assert all(row["label"].strip() and row["value"].strip() for row in details)


def test_only_the_apps_own_routine_step_gets_the_routine_card():
    arguments = {"action": "update", "filter": {"from": "Nikos"}}
    for metadata in (
        {"mcp_server_id": "other"},
        {"unverified_connector": True},
        {"destructive": True},
    ):
        assert "routine" not in _card(arguments, **metadata)["title"]
