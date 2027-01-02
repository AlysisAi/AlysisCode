"""An owl's card for a step of the host's own says what the step does, never its bare id."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from alysis_code.acp.owl_decisions import approval_card
from tests.test_owl_approval_copy import VALIDATOR, _event
from tests.test_owl_permissions import _payload

#: Every tool of the host's own servers that can ask, with its actions, as the Owls list them.
STEPS = json.loads(
    (Path(__file__).parent / "fixtures/owl_host_steps.json").read_text(encoding="utf-8")
)
CALLS = [
    (step["server"], step["tool"], action)
    for step in STEPS
    for action in (step["actions"] or [None])
]


def _card(server: str, tool: str, arguments: dict[str, Any], **names: Any) -> dict[str, Any]:
    card = approval_card(_payload(server, tool, arguments, host_mcp_tool=tool), {}, **names)
    VALIDATOR.validate(_event(card))
    return card


def _rows(card: dict[str, Any]) -> dict[str, str]:
    return {row["label"]: row["value"] for row in card["details"]}


@pytest.mark.parametrize(("server", "tool", "action"), CALLS)
def test_no_step_of_the_host_is_asked_about_by_its_id(server, tool, action) -> None:
    arguments = {"name": "σημειώσεις", **({"action": action} if action else {})}
    card = _card(server, tool, arguments)
    assert not card["title"].casefold().startswith(tool.replace("_", " "))
    assert card["action"] != "take that action"
    operation = card.get("raw", {}).get("operationId")
    if operation is None:  # Its fixed words carry their own keys.
        copied = approval_card(_payload(server, tool, arguments, host_mcp_tool=tool), {}, copy=True)
        assert copied["copy"]["title"]["key"] not in ("title.operation", "title.operationScope")
    else:
        assert re.fullmatch(r"[a-z]+(?:[A-Z][a-z]+)+", operation)


def test_a_card_says_whether_something_is_added_or_removed() -> None:
    server = {"name": "notes", "command": "npx", "args": ["-y", "σημειώσεις-mcp"]}
    added = _card("agents", "mcp_server", {"action": "add", **server})
    assert added["title"] == "Connect this tool server?"
    assert _rows(added) == {"Name": "notes", "Command": "npx", "Arguments": "-y, σημειώσεις-mcp"}
    removed = _card("agents", "mcp_server", {"action": "remove", "name": "notes"})
    assert removed["title"] == "Remove this tool server and its saved keys?"
    # An action this version doesn't know is still named on the card's request.
    other = _card("agents", "mcp_server", {"action": "clone", "name": "notes"})
    assert other["title"] == "Change the connected tool servers?"
    assert '"clone"' in other["raw"]["request"]


@pytest.mark.parametrize(
    ("tool", "arguments", "title"),
    [
        ("show_screen", {"show": False}, "Stop showing the owl's screen in the call?"),
        ("show_screen", {"show": True}, "Show the owl's screen in the call?"),
        (
            "generate_video",
            {"prompt": "γάτα", "quote": True},
            "Look up what this video would cost?",
        ),
        ("publish_page", {"path": "a.html"}, "Publish this page for anyone with the link?"),
        ("publish_page", {"path": "a.html", "visibility": "owner"}, "Publish this page?"),
        ("check_back", {"cancel": "all"}, "Cancel a planned return to this chat?"),
        ("check_back", {}, "Look at the planned returns to this chat?"),
        ("check_back", {"when": "in 2 hours"}, "Come back to this chat later?"),
        ("post_to_thread", {"reaction": {"emoji": "👍"}}, "React to a message?"),
    ],
)
def test_a_step_without_an_action_field_says_what_it_does(tool, arguments, title) -> None:
    assert _card("agents", tool, arguments)["title"] == title


def test_a_message_is_shown_whole_and_a_long_page_is_cut() -> None:
    message = "Καλημέρα στην ομάδα. " * 100
    shown = _rows(_card("agents", "post_to_room", {"group_id": "g-1", "message": message}))
    assert shown == {"Message": message.strip()}
    page = _rows(_card("agents", "show_html", {"html": "<p>页</p>" * 200}))
    assert len(page["Content"]) == 600 and page["Content"].endswith("…")


def test_an_owl_goes_by_its_name_and_a_blank_field_shows_as_one() -> None:
    names = {"b-1": "Μαρία"}
    card = _card("agents", "propose_bot_deletion", {"bot_id": "b-1"}, owl_names=names)
    assert card["title"].startswith("Delete this owl") and _rows(card) == {"Owl": "Μαρία"}
    unknown = _card("agents", "propose_bot_deletion", {"bot_id": "b-2"}, owl_names=names)
    assert _rows(unknown) == {"Owl": "another owl"}
    assert _rows(_card("agents", "propose_profile", {"cwd": "", "reason": "é"})) == {
        "Folder": "—",
        "Reason": "é",
    }


def test_a_key_stays_off_the_card() -> None:
    key = "sk-" + "a1B2" * 9
    arguments = {"action": "add", "name": "n", "headers": {"Authorization": f"Bearer {key}"}}
    assert key not in json.dumps(_card("agents", "mcp_server", arguments))


@pytest.mark.parametrize("as_text", [False, True])
def test_a_step_called_through_another_tool_gets_its_own_card(as_text) -> None:
    inner = {"action": "delete", "skill_name": "αναφορές"}
    arguments = {
        "name": "skill_manage",
        "arguments": json.dumps(inner, ensure_ascii=False) if as_text else inner,
    }
    card = _card("agents", "use_tool", arguments)
    assert card["title"] == "Delete this skill?" and _rows(card) == {"Skill": "αναφορές"}
    unknown = _card("agents", "use_tool", {"name": "water_plants", "arguments": {}})
    assert unknown["title"].startswith("Water plants")


def test_another_servers_tool_of_the_same_name_keeps_its_own_words() -> None:
    card = approval_card(_payload("my-tools", "skill_manage", {"action": "delete"}), {})
    assert card["title"] == "Skill manage?"
