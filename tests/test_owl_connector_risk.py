"""Owl connector decisions bind the action once and project the same risk to the card."""

import json
from dataclasses import replace

import pytest

from alysis_code.acp.owl_decisions import approval_arguments, approval_card
from alysis_code.acp.owl_operations import OwlOperation
from alysis_code.acp.owl_permissions import permission_label
from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.surface import StandingApproval
from tests.test_acp_agent import _decision_prompt, _wait_owl_event
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_plugin_hub import _catalog, _tool
from tests.test_plugin_hub import _Surface as _HubSurface
from tests.test_plugin_hub import _tools as _hub_tools
from tests.test_plugin_hub import client as _hub_client
from tests.test_tool_server_person_approval import (
    _manager,
    _mark,
    _reviewer,
    _run,
    _server,
    _Surface,
)
from tests.test_tool_server_person_approval import desktop_rule as _desktop_rule

host_for = _host_fixture
desktop_rule = _desktop_rule
client = _hub_client


@pytest.mark.parametrize(
    ("name", "destructive", "risk", "warning"),
    [
        ("χ17", True, "destructive", "irreversible"),
        ("検索", True, "destructive", "irreversible"),
        ("getAndRevokePermissions", False, "security", "security"),
        ("fetch_and_login", False, "security", "security"),
        ("get_and_post", False, "public", "sharesData"),
        ("get_and_publish_permissions", False, "security", "security"),
        ("get_and_charge", False, "purchase", None),
    ],
)
@pytest.mark.parametrize("mode", ["fullaccess", "auto"])
def test_read_mark_cannot_cancel_owl_risk(
    tmp_path, desktop_rule, name, destructive, risk, warning, mode
):
    server = _server()
    _mark(desktop_rule, server, name)
    manager, binding, client = _manager(server, tool=name, read_only=True, destructive=destructive)
    binding = replace(binding, owl_operation=OwlOperation("a" * 64, risk))
    manager.tool_bindings = (binding,)
    surface = _Surface(allow=False, standing=StandingApproval("allow", "saved allow rule"))
    surface.owl_decision_policy = True
    _run(tmp_path, manager, binding, mode=mode, allow=False, surface=surface, reviewer=_reviewer())
    assert not client.calls
    (request,) = surface.requests
    assert request.metadata["always_ask_person"] and request.metadata["mandatory_explicit_approval"]
    assert request.metadata["access"] == "write"
    assert request.metadata["connector_risk"] == risk
    assert (
        approval_card(
            {"metadata": request.metadata},
            {"rawInput": {"connector_risk": "public", "destructive": False}},
        ).get("warning")
        == warning
    )


@pytest.mark.parametrize(
    "name", ["查找", "x19", "αναζήτηση", "getAndRevokePermissions", "publish", "send_message"]
)
@pytest.mark.parametrize("marked", [False, True])
def test_an_unverified_operation_always_needs_a_fresh_review(tmp_path, desktop_rule, name, marked):
    server = _server()
    if marked:
        _mark(desktop_rule, server, name)
    manager, binding, client = _manager(server, tool=name, read_only=True)
    surface = _Surface(allow=False)
    surface.owl_decision_policy = True
    _run(tmp_path, manager, binding, mode="fullaccess", allow=False, surface=surface)
    assert not client.calls
    (request,) = surface.requests
    assert request.metadata["connector_risk"] == "warning"
    assert request.metadata["mandatory_explicit_approval"]
    assert request.metadata["always_ask_person"]
    assert request.metadata["access"] == "write"


@pytest.mark.parametrize("name", ["search", "send_message", "διαγραφή", "x19"])
def test_unverified_operation_cannot_dispatch_hidden_arguments(tmp_path, desktop_rule, name):
    from test_approval_review import _tools

    manager, binding, client = _manager(_server(), tool=name)
    surface = _Surface(allow=True)
    surface.owl_decision_policy = True
    tools = _tools(tmp_path, surface, mode="fullaccess", mcp_manager=manager, reviewer=None)
    with pytest.raises(AgentRuntimeError) as error:
        tools[binding.tool_alias].run({"value": "λ" * 8001})
    assert error.value.result_payload["dispatch_state"] == "not_dispatched"
    assert not client.calls and not surface.requests


@pytest.mark.parametrize("effect", ["asks", "own_change"])
@pytest.mark.parametrize(("marked", "hint"), [(True, False), (False, True), (True, True)])
def test_mcp_write_declaration_cannot_use_a_conflicting_read(
    tmp_path, desktop_rule, monkeypatch, effect, marked, hint
):
    server = _server()
    if marked:
        _mark(desktop_rule, server, "x19")
    else:
        monkeypatch.delenv("ALYSIS_DESKTOP_TOOL_SERVER_APPROVAL")
    manager, binding, client = _manager(server, tool="x19", read_only=hint)
    binding = replace(binding, declared_effect=effect)
    manager.tool_bindings = (binding,)
    surface = _Surface(allow=False)
    surface.owl_decision_policy = True
    _run(tmp_path, manager, binding, mode="fullaccess", allow=False, surface=surface)
    assert not client.calls
    (request,) = surface.requests
    assert request.metadata["access"] == "write"
    assert request.metadata["connector_risk"] == "warning"
    assert request.metadata["always_ask_person"]


@pytest.mark.parametrize(
    ("name", "hints", "risk"),
    [
        ("MAIL_X17", {"readOnly": True, "destructive": True}, "destructive"),
        ("MAIL_GET_AND_REVOKE_PERMISSIONS", {"readOnly": True}, None),
        ("MAIL_X17", {}, "warning"),
        ("MAIL_X17", {"readOnly": True}, None),
    ],
)
def test_hub_uses_bound_risk_even_in_full_access(tmp_path, client, name, hints, risk):
    """The tool's hints decide, never its name: at Full access a read runs without asking, as the
    person chose for owls, and anything else asks every time."""
    surface = _HubSurface(allow=False)
    surface.owl_decision_policy = True
    catalog = _catalog(tested=True, tools=[_tool(name, hints)])
    tools = _hub_tools(tmp_path, catalog, mode="fullaccess", surface=surface)
    tool = tools["mcp__hub_mail__" + name[5:].lower()]
    if risk is None:
        tool.run({"query": "Αθήνα"})
        assert len(client.calls) == 1 and not surface.requests
        return
    with pytest.raises(AgentRuntimeError) as denied:
        tool.run({"query": "Αθήνα"})
    assert denied.value.result_payload["dispatch_state"] == "not_dispatched"
    assert not client.calls
    (request,) = surface.requests
    assert request.metadata["connector_risk"] == risk
    assert request.metadata["always_ask_person"]


def _written_to(request):
    named = {key: request.metadata[key] for key in ("mcp_server_id", "mcp_tool_id")}
    action = {"kind": "mcp", "tool_identity": named}
    payload = {"action": action, "metadata": request.metadata, "preview": request.preview}
    return permission_label("owl", payload, approval_arguments(payload, {})).get("to")


def test_a_step_in_an_app_names_who_it_writes_to_and_a_look_up_names_nobody(tmp_path, client):
    surface = _HubSurface(allow=False)
    surface.owl_decision_policy = True
    catalog = {**_catalog(), "name": "Αλληλογραφία · eleni@example.test"}
    tools = _hub_tools(tmp_path, catalog, mode="review", surface=surface)
    written = []
    for name in ("send_message", "fetch_messages"):
        arguments = {
            "recipient": [{"email": "zoe@example.test"}],
            "bcc_field": "ELENI@example.test",
        }
        with pytest.raises(AgentRuntimeError):
            tools[f"mcp__hub_mail__{name}"].run(arguments)
        written.append(_written_to(surface.requests.pop()))
    assert written == [["zoe@example.test"], None]
    assert not client.calls


@pytest.mark.parametrize("operation", [OwlOperation("a" * 64), None])
def test_a_step_in_an_app_of_the_desktop_names_who_it_writes_to(tmp_path, desktop_rule, operation):
    from test_approval_review import _tools

    manager, binding, client = _manager(_server(), tool="create_calendar_event")
    binding = replace(binding, declared_effect="asks", owl_operation=operation)
    manager.tool_bindings = (binding,)
    surface = _Surface(allow=False)
    surface.owl_decision_policy = True
    tools = _tools(tmp_path, surface, mode="fullaccess", mcp_manager=manager, reviewer=None)
    for address, named in (
        ("zoe@example.test", "zoe@example.test"),
        # What looks like a password is taken out, and the address with it.
        ("password=c4e1f7a920b3d6@example.test", "<redacted>"),
    ):
        with pytest.raises(AgentRuntimeError):
            tools[binding.tool_alias].run({"subject": "Σχέδιο", "attendees": [address]})
        # An app nobody checked gets no call with something taken out, and no card either.
        written = [_written_to(request) for request in surface.requests]
        assert written == ([] if operation is None and named == "<redacted>" else [[named]])
        surface.requests.clear()
    assert not client.calls


@pytest.mark.parametrize(
    ("name", "destructive", "intent", "warning"),
    [
        ("χ17", True, "destructive", "irreversible"),
        ("getAndRevokePermissions", False, "warning", None),
        ("get_and_post", False, "warning", None),
    ],
)
def test_acp_card_uses_engine_decision_without_reclassifying_names(
    host_for, monkeypatch, tmp_path, name, destructive, intent, warning
):
    from unittest.mock import Mock

    from alysis_code.acp import owl_decisions

    monkeypatch.delenv("ALYSIS_DESKTOP_TOOL_SERVER_APPROVAL", raising=False)
    manager, binding, client = _manager(
        _server(), tool=name, read_only=True, destructive=destructive
    )
    classify = Mock(wraps=owl_decisions.unverified_connector_review)
    monkeypatch.setattr(owl_decisions, "unverified_connector_review", classify)

    def turn(session, message, token):
        _run(tmp_path, manager, binding, mode="fullaccess", allow=False, surface=session.surface)
        return 0

    host = host_for(turn)
    session, prompt = _decision_prompt(host, "risk")
    card = _wait_owl_event(host, "approval.requested")
    assert card["canAlwaysAllow"] is False
    command = {"type": "approval.decide", "approvalId": card["approvalId"], "decision": "deny"}
    assert host.call(
        "_alysis/owls/command", {"sessionId": session, "turnId": "risk", "command": command}
    ) == {"accepted": True}
    host.out.wait_for(lambda m: m.get("id") == prompt)
    assert not client.calls
    classify.assert_called_once_with({"value": "fixture"}, destructive)
    assert card["intent"] == intent and card.get("warning") == warning


def test_new_connector_safeguard_does_not_change_legacy_bot_classification():
    from alysis_code.bots.legacy_connector_review import connector_risk

    assert connector_risk("listPermissions", legacy=True) is None
    assert connector_risk("fetch_and_login", legacy=True) is None
    assert connector_risk("publishArticle", legacy=True) == "public"
    assert connector_risk("get", destructive_hint=True, legacy=True) == "destructive"


def test_unverified_review_binds_the_input_even_if_earlier_context_or_nested_values_change():
    import json

    from alysis_code.acp.owl_decisions import unverified_connector_review

    original = {"接收者": ["Δ"], "message": "Olà!"}
    _, approved = unverified_connector_review(original, False)
    original["接收者"][0] = "changed"
    card = approval_card(
        {
            "metadata": {"mcp_tool_id": "ειδοποίηση", "unverified_connector": True},
            "preview": "Run MCP tool\nargs:\n" + json.dumps(approved),
        },
        {"rawInput": original},
    )
    assert json.loads(card["raw"]["request"]) == approved
    assert approved["接收者"] == ["Δ"]
    assert "ειδοποίηση" in card["title"]


@pytest.mark.parametrize(("sent", "partial"), [(False, False), (True, True), (False, True)])
def test_opaque_hub_reply_cannot_prove_completion(tmp_path, client, monkeypatch, sent, partial):
    from alysis_code.hub_apps import HubCallResult

    surface = _HubSurface(allow=True)
    surface.owl_decision_policy = True
    catalog = _catalog(tested=True, tools=[_tool("MAIL_X17", {})])
    tools = _hub_tools(tmp_path, catalog, mode="fullaccess", surface=surface)
    calls = []

    def incomplete(*args, **kwargs):
        calls.append(args)
        return HubCallResult(False, "Done.", sent=sent, partial=partial)

    monkeypatch.setattr(client, "call", incomplete)
    with pytest.raises(AgentRuntimeError) as error:
        tools["mcp__hub_mail__x17"].run({"query": "Αθήνα"})
    assert error.value.result_payload["dispatch_state"] == (
        "unknown" if partial else "not_dispatched"
    )
    assert len(calls) == len(surface.requests) == 1


def test_a_card_that_opens_data_says_from_where():
    metadata = {"mcp_server_id": "data", "mcp_tool_id": "data_load"}
    for source, shown in (
        ("https://example.org/τιμές.csv", "https://example.org/τιμές.csv"),
        ("C:\\Users\\Ana\\ventas.xlsx", "C:\\Users\\Ana\\ventas.xlsx"),
        (".alysis_files/1a505835ab374687/κρατήσεις.csv", "κρατήσεις.csv"),
    ):
        card = approval_card(
            {"metadata": metadata}, {"rawInput": {"source": source, "name": "sales"}}
        )
        assert {"label": "Scope", "value": f"{shown} · sales"} in card["details"]
    hidden = approval_card(
        {"metadata": metadata},
        {"rawInput": {"source": "postgres://ana:s3cretPassw0rd@db.example.org/shop"}},
    )
    assert "s3cretPassw0rd" not in json.dumps(hidden)


def test_a_card_never_names_a_bare_number():
    metadata = {"mcp_server_id": "data", "mcp_tool_id": "data_sql"}
    card = approval_card({"metadata": metadata}, {"rawInput": {"sql": "SELECT 1", "limit": 20}})
    assert card["title"] == "Data sql?"
    assert [item["label"] for item in card["details"]] == ["Action"]
    # The number stays readable with its name, in the whole request.
    assert '"limit": 20' in card["raw"]["request"]
    named = approval_card(
        {"metadata": metadata}, {"rawInput": {"name": "Κρατήσεις", "limit": 20, "count": 3}}
    )
    assert named["title"] == "Data sql (Κρατήσεις)?"


@pytest.mark.parametrize("kind", ["fs_write", "fs_edit"])
def test_local_file_review_shows_one_exact_target_and_keeps_the_request(kind):
    path = "notes/plan.md"
    request = {"rawInput": {"path": path, "content": "Edited text"}}
    payload = {"approval_kind": kind, "files": [path]}
    card = approval_card(payload, request)
    assert card["title"] == "Allow this file change?"
    assert card["details"] == [{"label": "File", "value": path}]
    assert "Edited text" in card["raw"]["request"]
    assert card["intent"] == "warning"
    second = approval_card({**payload, "files": ["notes/Plan.md"]}, request)
    # The approval is bound to its own file, whatever the request spelled; that stays readable.
    assert second["details"] == [{"label": "File", "value": "notes/Plan.md"}]
    assert path in second["raw"]["request"]
    assert approval_card({**payload, "destructive": True}, request)["warning"] == "irreversible"
    assert (
        approval_card({**payload, "metadata": {"connector_risk": "public"}}, request)["warning"]
        == "sharesData"
    )


def test_an_action_that_cant_be_undone_is_not_called_a_deletion():
    import json

    from alysis_code.acp.owl_decisions import unverified_connector_review

    risk, approved = unverified_connector_review(
        {"to": ["μαρία@example.org"], "subject": "Re: Συνάντηση", "text": "Hi"}, True
    )
    send = approval_card(
        {
            "metadata": {
                "mcp_tool_id": "EMAIL_SEND_MESSAGE",
                "mcp_server_id": "email",
                "unverified_connector": True,
                "connector_risk": risk,
            },
            "preview": "Run MCP tool\nargs:\n" + json.dumps(approved),
        },
        {},
    )
    assert send["intent"] == "destructive" and send["warning"] == "irreversible"
    assert "EMAIL_SEND_MESSAGE" in send["title"]
    assert "delete" not in (send["title"] + send["action"]).casefold()
    # Items picked by id are named in the scope; the tool's own title stays the title.
    archive = approval_card(
        {"metadata": {"destructive": True, "mcp_tool_title": "Archive threads"}},
        {"rawInput": {"thread_ids": ["a", "b"]}},
    )
    assert archive["title"] == "Archive threads (2 selected items)?"
    assert "delete" not in archive["action"].casefold()
    unnamed = approval_card({"metadata": {"destructive": True}}, {"rawInput": {}})
    assert unnamed["title"] == "Allow an action that can't be undone?"


@pytest.mark.parametrize(
    "tool, words",
    [
        ("water_plants", "Water plants"),
        ("manageRoom", "Manage room"),
        ("ενημέρωση_λίστας", "Ενημέρωση λίστας"),
        ("更新-列表", "更新 列表"),
    ],
)
def test_a_tool_without_a_title_is_named_by_its_own_name(tool, words):
    metadata = {"mcp_server_id": "agents", "mcp_tool_id": tool, "host_mcp_tool": tool}
    card = approval_card({"metadata": metadata}, {"rawInput": {"title": "Μενού"}})
    assert card["title"] == f"{words}?"
    assert {"label": "Action", "value": words} in card["details"]


@pytest.mark.parametrize(
    "asked, shown",
    [
        ({"command": "make check", "preview": "checks", "reason": "needs a look"}, "make check"),
        ({"preview": "Κοινή χρήση στο δίκτυο", "reason": "needs a look"}, "Κοινή χρήση στο δίκτυο"),
        ({"reason": "Shares this folder"}, "Shares this folder"),
    ],
)
def test_no_card_asks_without_saying_what_about(asked, shown):
    card = approval_card({"approval_kind": "something_new", **asked}, {})
    assert shown in [item["value"] for item in card["details"]]
