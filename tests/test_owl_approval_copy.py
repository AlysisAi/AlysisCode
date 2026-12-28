"""An owl's approval card carries the keys of its fixed words only for a host that asked for them."""

import json
import os
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from alysis_code.acp.owl_decisions import CARD_WORDS, approval_card, card_words
from alysis_code.surface import ApprovalRequest
from tests.test_acp_agent import _owl_prompt, _wait_owl_event
from tests.test_acp_agent import host_for as _host_fixture

host_for = _host_fixture
SCHEMA = json.loads(
    (Path(__file__).resolve().parents[1] / "contracts/owls-turn-events/schema.json").read_text(
        encoding="utf-8"
    )
)
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=Draft202012Validator.FORMAT_CHECKER)
AGENTS = {"mcp_server_id": "agents"}


def _event(card: dict) -> dict:
    return {
        "v": 1,
        "turnId": "turn",
        "owlId": "owl",
        "seq": 1,
        "at": "2026-12-22T12:00:00Z",
        "type": "approval.requested",
        "approvalId": "approval",
        "canAlwaysAllow": False,
        "expiresAt": "2026-12-22T12:30:00Z",
        **card,
    }


def _english(ref: dict | None) -> str:
    assert ref is not None
    return card_words(ref["key"], **ref.get("params", {}))


def _keys(card: dict) -> list[str]:
    copy = card.get("copy", {})
    keys = [copy[part]["key"] for part in ("title", "action") if part in copy]
    for detail in card["details"]:
        keys += [ref["key"] for ref in detail.get("copy", {}).values()]
    return keys


def _values(card: dict, *, blank: bool = False) -> list:
    refs = [detail.get("copy", {}).get("value") for detail in card["details"]]
    return refs if blank else [ref for ref in refs if ref]


# Each case: payload, tool call, owl names. Together they reach every fixed word an approval card has.
CASES = {
    "replace a named file": (
        {
            "preview": "Replace informe.docx",
            "files": ["informe.docx"],
            "metadata": {"destructive": True, "owl_file_replace": True},
        },
        {},
        {},
    ),
    "replace a file": (
        {"files": ["a.txt", "b.txt"], "metadata": {"destructive": True, "owl_file_replace": True}},
        {},
        {},
    ),
    "app operation with scope": (
        {"metadata": {"mcp_server_title": "Gmail", "mcp_tool_title": "Send a message"}},
        {"rawInput": {"target": "Μαρία"}},
        {},
    ),
    "app operation": (
        {"metadata": {"mcp_server_title": "Notion", "mcp_tool_title": "Archive page"}},
        {"rawInput": {"body": "x"}},
        {},
    ),
    "operation alone": ({"metadata": {"mcp_tool_title": "Publish the site."}}, {}, {}),
    "delete with scope": ({"destructive": True}, {"rawInput": {"path": "αρχεία/παλιά"}}, {}),
    "delete in an app": ({"metadata": {"destructive": True, "mcp_server_title": "Drive"}}, {}, {}),
    "delete": ({"destructive": True}, {}, {}),
    "command with scope": ({}, {"kind": "execute", "rawInput": {"label": "ls -la"}}, {}),
    "command in an app": ({"metadata": {"mcp_server_title": "Terminal"}}, {"kind": "execute"}, {}),
    "command": ({}, {"kind": "execute"}, {}),
    "change with scope": ({}, {"rawInput": {"name": "Q3 report"}}, {}),
    "change in an app": ({"metadata": {"mcp_server_title": "Linear"}}, {}, {}),
    "change": ({}, {}, {}),
    "delete selected": (
        {"metadata": {"connector_risk": "destructive"}},
        {"rawInput": {"ids": ["1", "2", "3"], "account": "work"}},
        {},
    ),
    "delete one selected in an app": (
        {"metadata": {"connector_risk": "destructive", "mcp_server_title": "Mail"}},
        {"rawInput": {"message_ids": [7]}},
        {},
    ),
    "forget memories everywhere": (
        {"metadata": {**AGENTS, "host_mcp_tool": "memory_update"}},
        {"rawInput": {"action": "forget", "scope": "everywhere", "old_text": "likes tea"}},
        {},
    ),
    "forget memories": (
        {"metadata": {**AGENTS, "host_mcp_tool": "memory_update"}},
        {"rawInput": {"action": "forget"}},
        {},
    ),
    "remove a note here": (
        {"metadata": {**AGENTS, "host_mcp_tool": "memory_update"}},
        {"rawInput": {"action": "remove", "scope": "thread", "old_text": "Λίστα"}},
        {},
    ),
    "remove a note everywhere": (
        {"metadata": {**AGENTS, "host_mcp_tool": "memory_update"}},
        {"rawInput": {"action": "remove", "scope": "everywhere"}},
        {},
    ),
    "remove a note": (
        {"metadata": {**AGENTS, "host_mcp_tool": "memory_update"}},
        {"rawInput": {"action": "remove"}},
        {},
    ),
    "routine": (
        {
            "metadata": {
                **AGENTS,
                "host_mcp_tool": "trigger",
                "owl_schedule_preview": {
                    "name": "Πρωινή σύνοψη",
                    "when": "Every day at 08:00",
                    "instructions": "Summarise my inbox",
                    "nextRun": "Tomorrow 08:00",
                    "owl": "Rowan",
                    "settings": "Quiet",
                    "cloud": True,
                    "runOnStartup": True,
                    "forBotId": "rowan",
                },
            }
        },
        {},
        {},
    ),
    "new owl": (
        {"metadata": {**AGENTS, "host_mcp_tool": "create_bot"}},
        {"rawInput": {"name": "Ada", "role": "Research", "instructions": "Read papers"}},
        {},
    ),
    "share with named owls": (
        {"metadata": {**AGENTS, "host_mcp_tool": "coordinate_bots"}},
        {"rawInput": {"bot_ids": ["ada", "bo"], "message": "Check", "done_when": "Done"}},
        {"ada": "Ada", "bo": "Bo"},
    ),
    "share with owls": (
        {"metadata": {**AGENTS, "host_mcp_tool": "coordinate_bots"}},
        {"rawInput": {"bot_ids": ["ada", "bo"], "message": "Check"}},
        {},
    ),
    "share with an owl": (
        {"metadata": {**AGENTS, "host_mcp_tool": "coordinate_bots"}},
        {"rawInput": {"bot_ids": ["ada"], "message": "Check"}},
        {},
    ),
}


@pytest.mark.parametrize("case", CASES)
def test_card_words_carry_keys_that_say_exactly_what_the_english_card_says(case):
    payload, call, names = CASES[case]
    plain = approval_card(payload, call, owl_names=names)
    keyed = approval_card(payload, call, owl_names=names, copy=True)
    # The English card is the same with or without keys, and a host that asked for none gets none.
    assert "copy" not in plain and all("copy" not in detail for detail in plain["details"])
    assert {**keyed, "details": [], "copy": None} == {**plain, "details": [], "copy": None}
    assert [(d["label"], d["value"]) for d in keyed["details"]] == [
        (d["label"], d["value"]) for d in plain["details"]
    ]
    copy = keyed["copy"]
    assert _english(copy["action"]) == keyed["action"]
    if "title" in copy and not case.startswith("delete"):
        assert _english(copy["title"]) + "?" == keyed["title"]
    for detail in keyed["details"]:
        assert _english(detail["copy"]["label"]) == detail["label"]
    for detail, ref in zip(keyed["details"], _values(keyed, blank=True), strict=True):
        assert ref is None or detail["label"] == "Action" or _english(ref) == detail["value"]
    assert VALIDATOR.is_valid(_event(keyed)), list(VALIDATOR.iter_errors(_event(keyed)))
    assert VALIDATOR.is_valid(_event(plain))


def test_every_fixed_word_has_a_key_the_contract_names_and_some_card_uses():
    assert set(CARD_WORDS) <= set(SCHEMA["$defs"]["ApprovalCopyKey"]["enum"])
    used = {
        key
        for payload, call, names in CASES.values()
        for key in _keys(approval_card(payload, call, owl_names=names, copy=True))
    }
    assert used == set(CARD_WORDS)


def test_a_step_that_cannot_be_undone_is_never_called_a_deletion_in_any_language():
    for case in CASES:
        if case.startswith("delete"):
            payload, call, _ = CASES[case]
            card = approval_card(payload, call, copy=True)
            # The English title says it; elsewhere the title asks and the warning says it.
            assert card["title"].startswith("Allow an action that can't be undone")
            assert card["copy"]["title"]["key"].startswith("title.allowChange")
            assert card["warning"] == "irreversible"


def test_words_from_the_tool_or_the_person_stay_as_given_and_travel_as_parameters():
    payload, call, _ = CASES["app operation with scope"]
    card = approval_card(payload, call, copy=True)
    assert card["title"] == "Send a message (Μαρία)?"
    assert card["copy"]["title"] == {
        "key": "title.operationScope",
        "params": {"operation": "Send a message", "scope": "Μαρία"},
    }
    # The operation the tool named is its own words, so its detail carries no key.
    action = next(d for d in card["details"] if d["label"] == "Action")
    assert action == {
        "label": "Action",
        "value": "Send a message",
        "copy": {"label": {"key": "label.action"}},
    }
    routine = approval_card(*CASES["routine"][:2], copy=True)
    assert routine["title"] == "Πρωινή σύνοψη" and "title" not in routine["copy"]
    when = routine["details"][0]
    assert when["value"] == "Every day at 08:00 · Also at startup"
    assert when["copy"]["value"] == {
        "key": "value.alsoAtStartup",
        "params": {"when": "Every day at 08:00"},
    }
    selected = approval_card(*CASES["delete selected"][:2], copy=True)
    assert selected["title"] == "Allow an action that can't be undone (3 selected items, work)?"
    scope = next(d for d in selected["details"] if d["label"] == "Scope")
    assert scope["value"] == "3 selected items · work"
    assert scope["copy"]["value"] == {
        "key": "value.selectedItemsScope",
        "params": {"count": 3, "scope": "work"},
    }


def test_a_value_that_cannot_travel_as_one_line_keeps_only_its_english_words():
    payload, call, _ = CASES["share with named owls"]
    card = approval_card(payload, call, owl_names={"ada": "Ada\nLovelace", "bo": "Bo"}, copy=True)
    assert card["title"] == "Share this task with Ada\nLovelace, Bo?"
    assert "title" not in card["copy"]
    assert card["copy"]["action"] == {"key": "action.shareTask"}
    assert VALIDATOR.is_valid(_event(card))


def _prompt(host, turn_id, *, approval_copy):
    session_id = host.call(
        "session/new",
        {
            "cwd": os.fspath(host.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"owlTurnEvents": True}},
        },
    )["sessionId"]
    params = _owl_prompt(session_id, turn_id, "Σβήσε τα επιλεγμένα")
    params["_meta"]["alysis"]["owlTurn"]["decisionCards"] = 1
    if approval_copy is not None:
        params["_meta"]["alysis"]["owlTurn"]["approvalCopy"] = approval_copy
    return session_id, host.request("session/prompt", params)


@pytest.mark.parametrize("approval_copy", [1, None, 2, True])
def test_only_a_turn_that_asks_for_approval_copy_gets_it(host_for, approval_copy):
    def turn(session, message, token):
        request = ApprovalRequest(
            kind="mcp",
            reason="This changes data.",
            preview="Delete selected items",
            metadata={"destructive": True, "mcp_server_title": "Drive"},
        )
        session.surface.request_approval(request)
        token.throw_if_cancelled()
        return 0

    host = host_for(turn)
    initialized = host.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    assert initialized["agentCapabilities"]["_meta"]["alysis"]["owlApprovalCopy"] == 1
    session, prompt = _prompt(host, "copy-turn", approval_copy=approval_copy)
    card = _wait_owl_event(host, "approval.requested")
    assert card["title"] == "Allow an action that can't be undone in Drive?"
    if type(approval_copy) is int and approval_copy == 1:
        assert card["copy"] == {
            "title": {"key": "title.allowChangeIn", "params": {"app": "Drive"}},
            "action": {"key": "action.takeAction"},
        }
        # Nothing says what the action is, so no line stands for it.
        assert [d["copy"]["label"]["key"] for d in card["details"]] == ["label.app"]
    else:
        assert "copy" not in card
        assert all("copy" not in detail for detail in card["details"])
    assert VALIDATOR.is_valid(card)
    host.send({"method": "session/cancel", "params": {"sessionId": session}})
    host.out.wait_for(lambda m: m.get("id") == prompt)
