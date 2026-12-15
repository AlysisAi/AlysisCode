"""A person can check the target and reach of each memory removal before allowing it."""

import json

import pytest

from alysis_code.acp.owl_decisions import approval_card
from alysis_code.acp.owl_turn import OwlTurnStream

HOST = {"mcp_server_id": "agents", "host_mcp_tool": "memory_update"}


@pytest.mark.parametrize(
    ("action", "scope", "shared", "conversation"),
    [
        ("remove", "thread", False, True),
        ("remove", "everywhere", False, False),
        ("remove", None, False, True),
        ("forget", "thread", False, True),
        ("forget", "everywhere", True, False),
        ("forget", None, True, True),
    ],
)
def test_memory_review_limits_scope_and_displays_match_only_during_review(
    action, scope, shared, conversation
):
    passage = "παλιό έργο"
    args = {"action": action, "old_text": passage, "read_version": "internal-version"}
    if scope:
        args["scope"] = scope
    card = approval_card({"metadata": HOST}, {"rawInput": args})
    assert card["title"].startswith("Forget" if action == "forget" else "Remove")
    assert card["details"][0]["value"] == passage
    where = card["details"][1]["value"]
    assert ("shared profile" in where) is shared
    assert ("conversation" in where) is conversation
    assert ("owl" in where) is (scope != "thread")
    assert card["intent"] == "destructive" and card["warning"] == "irreversible"
    assert card["raw"] == {"operationId": "memoryRemoval"}
    assert "internal-version" not in str(card)
    assert passage not in card["title"] + card["action"]

    events = []
    stream = OwlTurnStream(("request", "owl"), lambda frame: events.append(frame["event"]))
    stream.emit(
        "approval.requested",
        approvalId="one",
        canAlwaysAllow=False,
        expiresAt="2030-01-01T10:00:00Z",
        **card,
    )
    assert events[-1]["details"] == card["details"]


@pytest.mark.parametrize("prefix", ["mcp__agents__memory_update\n", "Run tool\nargs:\n"])
def test_memory_preview_redacts_credentials_and_keeps_destructive_warning(prefix):
    payload = {
        "metadata": {**HOST, "destructive": True},
        "preview": prefix
        + json.dumps({"action": "remove", "old_text": "password=not-for-display"}),
    }
    card = approval_card(payload, {})
    assert card["title"] == "Remove this saved note?"
    assert card["intent"] == "destructive"
    assert "not-for-display" not in str(card) and "old_text" not in str(card)


def test_memory_card_is_only_used_for_trusted_removal():
    for metadata, action in (
        ({"mcp_server_id": "agents", "mcp_tool_id": "memory_update"}, "forget"),
        ({**HOST, "mcp_server_id": "other"}, "forget"),
        (HOST, "prefer"),
    ):
        card = approval_card({"metadata": metadata}, {"rawInput": {"action": action}})
        assert "memoryRemoval" not in str(card)
