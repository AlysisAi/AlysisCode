"""The person's own request is the permission for what stays inside the owl's own computer.

The host vouches per prompt that the person started the turn and names that computer's tools
(``_meta.alysis.personRequest``); those calls run without a review or a card, in every mode.
Everything else keeps the approval mode: input to websites, other servers, tools that ask every
time, and every turn the person didn't start.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent_loop import build_tools
from alysis_code.bots.browser_tools import DEFINITIONS as BROWSER_DEFINITIONS
from alysis_code.bots.browser_tools import NO_WEBSITE_APPROVAL_TOOLS
from alysis_code.bots.desktop import DEFINITIONS as DESKTOP_DEFINITIONS
from alysis_code.bots.owl_system import ROUTINE_QUIET
from alysis_code.config import AppConfig
from alysis_code.mcp.config import host_server_id
from alysis_code.mcp.manager import McpToolBinding
from alysis_code.mcp.person_approval import TOOL_SERVER_APPROVAL_ENV
from alysis_code.owl_computer.host import (
    NO_WEBSITE_INPUT_META,
    OWN_COMPUTER_META,
    gives_no_website_input,
    stays_inside,
)
from alysis_code.owl_computer.mcp_server import mcp_tool
from alysis_code.person_request import (
    OwnComputerGrant,
    PersonRequestError,
    asked_by_host,
    every_turn_grant,
    grant_scope,
    mounted_owl_server,
    owl_host_action,
    owl_host_action_by_request,
    own_computer_grant,
    permitted_by_request,
    tool_gives_no_website_input,
    tool_only_browses,
    tool_only_starts,
    tool_stays_in_own_computer,
    tool_tells_outcome,
    turn_tools,
)
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, ApprovalRequest, NoopSurface
from alysis_code.tools.availability import is_tool_unavailable_result

GRANT = OwnComputerGrant(frozenset({"computer"}), frozenset({("agents", "vm_exec")}))


class _Client:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def call_tool(self, *, tool_name: str, arguments: dict[str, Any], **_extra: Any) -> Any:
        self.calls.append(tool_name)
        return SimpleNamespace(
            is_error=False,
            content=[{"type": "text", "text": "done"}],
            content_summary="done",
            structured_content=None,
            extracted_text="done",
        )


class _Manager:
    active_servers = ()

    def __init__(self, *bindings: McpToolBinding) -> None:
        self.tool_bindings = tuple(bindings)


class _Surface(NoopSurface):
    def __init__(self, *, owl: bool = False) -> None:
        super().__init__()
        self.requests: list[ApprovalRequest] = []
        # An owl's turn: risky app actions get the owl's typed decision card.
        self.owl_decision_policy = owl

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(allow=True)


def _binding(
    client: _Client,
    *,
    server: str = "computer",
    tool: str = "computer_run",
    stays_inside: bool = True,
    effect: str | None = None,
    destructive: bool = False,
) -> McpToolBinding:
    return McpToolBinding(
        server_id=server,
        tool_name=tool,
        tool_alias=f"mcp__{server}__{tool}",
        description="A tool",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}},
        client=client,
        declared_effect=effect,  # type: ignore[arg-type]
        own_computer_hint=stays_inside,
        destructive_hint=destructive,
    )


def _tools(root: Path, binding: McpToolBinding, *, mode: str, surface: Any) -> dict[str, Any]:
    git = root / ".git" / "refs" / "heads"
    git.mkdir(parents=True, exist_ok=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (git / "main").write_text("0" * 40 + "\n", encoding="utf-8")
    return build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=SessionStore(
            enabled=True,
            sessions_dir=root / "sessions",
            session_id="person-request",
            cwd=str(root),
            repo_root=str(root),
        ),
        mode=mode,
        yes=False,
        cfg=AppConfig(model="test-model", base_url="https://api.openai.com/v1"),
        api_key="key",
        non_interactive=False,
        deny_write_prefixes=None,
        allow_write_globs=None,
        verification_enabled=True,
        skills_enabled=False,
        subagents_enabled=False,
        subagent_depth=0,
        subagent_registry={},
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        mcp_manager=_Manager(binding),  # type: ignore[arg-type]
    )


# What the host may say -------------------------------------------------------------------------


def test_the_host_names_a_server_by_its_word_or_tools_by_name() -> None:
    assert (
        own_computer_grant({"ownComputer": {"computer": True, "agents": ["vm_exec"], "x": False}})
        == GRANT
    )
    assert own_computer_grant(None) is None
    assert own_computer_grant({}) is None
    assert own_computer_grant({"ownComputer": {"computer": False}}) is None


def test_server_names_map_to_ids_the_way_mounted_servers_do() -> None:
    grant = own_computer_grant({"ownComputer": {"Υπολογιστής": True, "Agents": ["vm_exec"]}})
    assert grant is not None
    assert grant.declared_servers == {host_server_id("Υπολογιστής")}
    assert grant.tools == {(host_server_id("Agents"), "vm_exec")}


@pytest.mark.parametrize(
    "value",
    [
        "all",
        ["computer"],
        {"ownComputer": ["computer"]},
        {"ownComputer": {"computer": "yes"}},
        {"ownComputer": {"computer": 1}},
        {"ownComputer": {"agents": ["vm_exec", 3]}},
        {"ownComputer": {"agents": [""]}},
        {"ownComputer": {"": True}},
        {"ownComputer": {f"s{index}": True for index in range(17)}},
        {"ownComputer": {"agents": [f"t{index}" for index in range(65)]}},
        {"owlHostActions": ["third-party"]},
        {"owlHostActions": True},
        {"receiptServers": "alysis-your-computer"},
        {"receiptServers": [""]},
        {"receiptServers": [f"s{index}" for index in range(17)]},
        {"askingServers": "alysis-your-computer"},
        {"askingServers": [""]},
        {"askingServers": [3]},
        {"askingServers": [f"s{index}" for index in range(17)]},
    ],
)
def test_anything_malformed_is_refused_never_half_read(value: Any) -> None:
    with pytest.raises(PersonRequestError):
        own_computer_grant(value)


def test_the_host_names_the_servers_whose_word_that_a_step_ran_through_it_vouches_for() -> None:
    grant = own_computer_grant({"receiptServers": ["Alysis Your Computer"]})
    assert grant is not None
    assert grant.receipt_servers == {host_server_id("Alysis Your Computer")}
    assert grant.vouches_completion(host_server_id("Alysis Your Computer"))
    # It vouches for nothing else, and permits nothing by itself.
    assert not grant.vouches_completion("calendar")
    assert not grant.permits(host_server_id("Alysis Your Computer"), "run_command", True)
    assert OwnComputerGrant.from_payload(grant.to_payload()) == grant
    assert own_computer_grant({"receiptServers": []}) is None


def test_the_host_names_the_servers_that_ask_the_person_themselves() -> None:
    grant = own_computer_grant({"askingServers": ["Alysis Your Computer"]})
    assert grant is not None
    assert grant.asking_servers == {host_server_id("Alysis Your Computer")}
    assert grant.host_asks(host_server_id("Alysis Your Computer"))
    # It covers no other server, permits nothing by itself and vouches for no step.
    assert not grant.host_asks("calendar")
    assert not grant.permits(host_server_id("Alysis Your Computer"), "run_command", False)
    assert not grant.vouches_completion(host_server_id("Alysis Your Computer"))
    assert OwnComputerGrant.from_payload(grant.to_payload()) == grant
    assert own_computer_grant({"askingServers": []}) is None
    with pytest.raises(PersonRequestError):
        OwnComputerGrant.from_payload({**grant.to_payload(), "asking_servers": "x"})
    with grant_scope(grant):
        assert asked_by_host(host_server_id("Alysis Your Computer"))
        assert not asked_by_host(None)
    assert not asked_by_host(host_server_id("Alysis Your Computer"))


def test_a_queued_grant_reads_back_the_same_and_a_tampered_one_is_refused() -> None:
    assert OwnComputerGrant.from_payload(GRANT.to_payload()) == GRANT
    assert OwnComputerGrant.from_payload(None) is None
    for bad in ("computer", {"declared_servers": "computer", "tools": []}, {"tools": [["a"]]}):
        with pytest.raises(PersonRequestError):
            OwnComputerGrant.from_payload(bad)


@pytest.mark.parametrize(
    ("server", "tool", "arguments", "approval_needed"),
    [
        (
            "agents",
            "memory_update",
            {"action": "prefer", "text": "Keine Termine mittwochs."},
            False,
        ),
        ("agents", "memory_update", {"action": "forget", "old_text": "private fact"}, True),
        ("agents", "memory_update", {"action": "remove", "old_text": "古い情報"}, True),
        ("agents", "create_bot", {"name": "Λύρα", "role": "Μουσική"}, True),
        ("agents", "coordinate_bots", {"bot_ids": ["one"], "message": "Γράψε"}, True),
        ("agents", "trigger", {"action": "create", "when": "schedule"}, False),
        ("agents", "trigger", {"action": "create", "when": "webhook"}, True),
        ("agents", "trigger", {"action": "run_now", "when": "schedule"}, True),
        ("agents", "trigger", {"action": "create", "when": "schedule", "for_bot_id": "peer"}, True),
        ("data", "data_describe", {}, False),
        ("data", "data_describe", {"target": "SELECT 1"}, True),
        ("external", "memory_update", {"action": "prefer"}, True),
        ("email", "EMAIL_SEND_MESSAGE", {"to": ["ana@example.org"], "subject": "Hola"}, True),
        ("email", "EMAIL_SAVE_DRAFT", {"subject": "Черновик", "text": "Привет"}, True),
        ("email", "EMAIL_MOVE_MESSAGES", {"uids": [7], "role": "junk"}, True),
    ],
)
def test_direct_host_action_grant_is_scoped_to_its_operation(
    tmp_path, server, tool, arguments, approval_needed
):
    grant = own_computer_grant({"owlHostActions": ["agents", "data", "email"]})
    assert grant is not None
    persisted = OwnComputerGrant.from_payload(grant.to_payload())
    surface = _Surface()
    client = _Client()
    binding = _binding(client, server=server, tool=tool, stays_inside=False)
    tools = _tools(tmp_path, binding, mode="workspace-write", surface=surface)

    tools[binding.tool_alias].run(arguments)
    assert len(surface.requests) == 1
    with grant_scope(persisted):
        tools[binding.tool_alias].run(arguments)
    assert len(surface.requests) == 1 + approval_needed
    assert client.calls == [tool, tool]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        (
            "create_bot",
            {"name": "Taal", "role": "Schrijven", "instructions": "Schrijf in het Nederlands."},
        ),
        ("coordinate_bots", {"bot_ids": ["one"], "message": "Γράψε μια περίληψη."}),
        ("memory_update", {"action": "remove", "old_text": "古い情報"}),
        ("trigger", {"action": "run_now", "when": "schedule"}),
    ],
)
def test_loading_a_host_action_never_grants_approval(tmp_path, monkeypatch, name, arguments):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
    from alysis_code.agent.owl_team import scope_team_tools
    from alysis_code.agent.tool_discovery import install_tool_discovery, model_visible
    from alysis_code.bots.owl_system import OwlProfile

    class Refused(_Surface):
        def request_approval(self, request):
            self.requests.append(request)
            return ApprovalDecision(allow=False)

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), Refused()
    binding = _binding(client, server="agents", tool=name, stays_inside=False)
    session = SimpleNamespace(
        owl_profile=OwlProfile("one", "Alysis Owl", general_assistant=True, chief_of_staff=True),
        own_computer_grant=own_computer_grant({"owlHostActions": ["agents"]}),
    )
    tools = _tools(tmp_path, binding, mode="review", surface=surface)
    install_tool_discovery(tools, compact_owl_catalog=True, up_front_schema_chars=0)
    scoped = turn_tools(session, tools)
    scope_team_tools(session, scoped)
    assert not model_visible(scoped[binding.tool_alias])
    scoped["tool_search"].run({"names": [binding.tool_alias]})
    assert model_visible(scoped[binding.tool_alias])
    assert not surface.requests and not client.calls
    with pytest.raises(AgentRuntimeError, match="not approved"):
        scoped[binding.tool_alias].run(arguments)
    assert [r.metadata["host_mcp_tool"] for r in surface.requests] == [name]
    assert not client.calls


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.parametrize(
    ("action", "check"), [("create", "review"), ("review", "review"), ("create", "preview")]
)
@pytest.mark.parametrize("named", [True, False])
def test_host_schedule_is_reviewed_once_before_the_exact_change(
    tmp_path, monkeypatch, mode, allow, action, check, named
):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
    from alysis_code.acp.owl_decisions import approval_card

    args = {
        "action": action,
        "when": "schedule",
        "schedule": {"type": "weekly", "weekdays": ["sunday"], "time": "11:05"},
        "name": "Σύνοψη",
        "instructions": "Σύνοψέ μου τις εκκρεμότητες.",
    }
    preview = {
        "name": args["name"],
        "instructions": args["instructions"],
        "when": "Sundays at 11:05 AM",
        "nextRun": "Dec 20, 2026, 11:05 AM",
    }
    log = []

    class Client(_Client):
        def call_tool(self, *, tool_name, arguments, **options):
            log.append(dict(arguments))
            response = super().call_tool(tool_name=tool_name, arguments=arguments, **options)
            if arguments["action"] == check:
                response.structured_content = {"schedulePreview": preview}
            return response

    class Review(_Surface):
        def request_approval(self, request):
            assert log == [{**args, "action": check}]
            self.requests.append(request)
            return ApprovalDecision(allow=allow)

    # What it runs on is clear from the schedule itself, also where the model doesn't name it.
    sent = args if named else {key: value for key, value in args.items() if key != "when"}
    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    binding = _binding(Client(), server="agents", tool="trigger", stays_inside=False)
    binding.parameters["properties"]["action"] = {"enum": ["create", check]}
    surface = Review(owl=True)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(own_computer_grant({"owlHostActions": ["agents"]})):
        if allow:
            tools[binding.tool_alias].run(sent)
        else:
            with pytest.raises(AgentRuntimeError, match="not approved"):
                tools[binding.tool_alias].run(sent)
    assert log == [{**args, "action": check}] + ([{**args, "action": "create"}] if allow else [])
    (request,) = surface.requests
    assert request.metadata["always_ask_person"] is True
    assert request.metadata["mandatory_explicit_approval"] is True
    card = approval_card({"metadata": request.metadata, "preview": request.preview}, {})
    assert card["title"] == args["name"]
    assert card["raw"] == {"operationId": "scheduleCreate"}
    assert {row["value"] for row in card["details"]} == {
        args["instructions"],
        preview["when"],
        preview["nextRun"],
    }


@pytest.mark.parametrize("action", ["review", "create"])
def test_another_owls_schedule_uses_its_name(tmp_path, monkeypatch, action):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
    from alysis_code.acp.owl_decisions import approval_card

    class Preview(_Client):
        def call_tool(self, *, tool_name, arguments, **options):
            assert arguments["action"] == "review"
            response = super().call_tool(tool_name=tool_name, arguments=arguments, **options)
            response.structured_content = {
                "schedulePreview": {
                    "name": "Bilan",
                    "instructions": "Vérifie les ventes.",
                    "when": "Every Monday",
                    "owl": "Lune",
                    "forBotId": "teammate",
                    "cloud": True,
                    "settings": "Continue in the same conversation. Queue overlapping runs.",
                }
            }
            return response

    class Decline(_Surface):
        def request_approval(self, request):
            self.requests.append(request)
            return ApprovalDecision(allow=False)

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    binding = _binding(Preview(), server="agents", tool="trigger", stays_inside=False)
    binding.parameters["properties"]["action"] = {"enum": ["create", "review"]}
    surface = Decline(owl=True)
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    grant = own_computer_grant({"owlHostActions": ["agents"]})
    data = {
        "action": action,
        "when": "schedule",
        "name": "Bilan",
        "instructions": "Vérifie les ventes.",
        "for_bot_id": " teammate ",
    }
    with grant_scope(grant):
        assert owl_host_action(grant, "agents", "trigger", data) == "targetSchedule"
        assert not owl_host_action_by_request("agents", "trigger", data)
        with pytest.raises(AgentRuntimeError, match="not approved"):
            tools[binding.tool_alias].run(data)
        (request,) = surface.requests
        card = approval_card({"metadata": request.metadata, "preview": request.preview}, {})
        assert {"Lune", "Cloud"} <= {row["value"] for row in card["details"]}
        assert [row["value"] for row in card["details"] if row["label"] == "Settings"] == [
            "Continue in the same conversation. Queue overlapping runs."
        ]
        assert "teammate" not in repr(card)


@pytest.mark.parametrize(
    "server, tool_name, args",
    [
        ("agents", "trigger", {"action": "create", "when": "schedule"}),
        ("agents", "memory_update", {"action": "append"}),
        ("data", "data_describe", {"id": "test"}),
    ],
)
@pytest.mark.parametrize("host", [True, False])
def test_displaced_host_grant_never_dispatches(
    tmp_path, monkeypatch, server, tool_name, args, host
):
    from dataclasses import replace

    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    (original,) = resolve_acp_mcp_servers([{"name": server, "command": "fixture"}], http=False)
    configured = replace(original, schemas_up_front=False)
    displaced = replace(original, id=server + "-2")
    monkeypatch.setattr(_Manager, "active_servers", (configured, displaced))
    client, surface = _Client(), _Surface(owl=True)
    identity = displaced.id if host else configured.id
    binding = _binding(client, server=identity, tool=tool_name, stays_inside=False)
    tool = _tools(tmp_path, binding, mode="fullaccess", surface=surface)[binding.tool_alias]
    with grant_scope(own_computer_grant({"owlHostActions": [server]})):
        with pytest.raises(AgentRuntimeError, match="which connection") as exc:
            tool.run(args)
    assert exc.value.result_payload["dispatch_state"] == "not_dispatched"
    assert not surface.requests and not client.calls


@pytest.mark.parametrize("owl", [True, False])
def test_missing_schedule_check_refuses_only_the_decision_capable_path(tmp_path, monkeypatch, owl):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=owl)
    binding = _binding(client, server="agents", tool="trigger", stays_inside=False)
    binding.parameters["properties"]["action"] = {"enum": ["create"]}
    tool = _tools(tmp_path, binding, mode="fullaccess", surface=surface)[binding.tool_alias]
    with grant_scope(own_computer_grant({"owlHostActions": ["agents"]})):
        args = {"action": "create", "when": "schedule", "name": "Report", "instructions": "Check"}
        if owl:
            with pytest.raises(AgentRuntimeError, match="preview") as exc:
                tool.run(args)
            assert exc.value.result_payload["dispatch_state"] == "not_dispatched"
            assert not client.calls
        else:
            tool.run(args)
            assert client.calls == ["trigger"]
    assert not surface.requests


def _schedule_host(tmp_path, monkeypatch, **fields):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    class Client(_Client):
        def call_tool(self, *, tool_name, arguments, **options):
            response = super().call_tool(tool_name=tool_name, arguments=arguments, **options)
            self.calls[-1] = arguments["action"]
            if arguments["action"] == "review":
                response.structured_content = {
                    "schedulePreview": {
                        "name": arguments["name"],
                        "when": "Monday",
                        "instructions": arguments["instructions"],
                        **fields,
                    }
                }
            return response

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = Client(), _Surface(owl=True)
    binding = _binding(client, server="agents", tool="trigger", stays_inside=False)
    binding.parameters["properties"]["action"] = {"enum": ["create", "preview", "review"]}
    tool = _tools(tmp_path, binding, mode="fullaccess", surface=surface)[binding.tool_alias]
    return tool, client, surface


@pytest.mark.parametrize(
    ("target", "fields"),
    [
        ("peer", {"owl": "Lune"}),
        ("peer", {"forBotId": "other", "owl": "Lune"}),
        ("peer", {"forBotId": "peer"}),
        (" ", {"forBotId": "", "owl": "Lune"}),
        (None, {"forBotId": "peer", "owl": "Lune"}),
        (None, {"settings": {"omitted": True}}),
        (None, {"instructions": "Check"}),
        (None, {"name": "Another report"}),
    ],
)
def test_mismatched_schedule_preview_refuses_the_write(tmp_path, monkeypatch, target, fields):
    tool, client, surface = _schedule_host(tmp_path, monkeypatch, **fields)
    args = {
        "action": "create",
        "when": "schedule",
        "name": "Report",
        "instructions": "Check files.",
    }
    if target is not None:
        args["for_bot_id"] = target
    with grant_scope(own_computer_grant({"owlHostActions": ["agents"]})):
        with pytest.raises(AgentRuntimeError, match="preview") as exc:
            tool.run(args)
    assert exc.value.result_payload["dispatch_state"] == "not_dispatched"
    assert client.calls == ["review"] and not surface.requests


# An owl's tool results keep strings up to their structured budget (bots/connector_results.py);
# a longer one arrives omitted, so its card could not show it in full.
_OWL_STRING_LIMIT = 64 * 1024


@pytest.mark.parametrize("size", [2000, 2001, _OWL_STRING_LIMIT + 1])
def test_schedule_instructions_are_reviewed_in_full_or_refused(tmp_path, monkeypatch, size):
    from alysis_code.acp.owl_decisions import approval_card
    from alysis_code.bots.connector_results import CONNECTOR_STRUCTURED_BYTES

    assert CONNECTOR_STRUCTURED_BYTES == _OWL_STRING_LIMIT
    tool, client, surface = _schedule_host(tmp_path, monkeypatch)
    instructions = ("Check files. " * (size // 13 + 1))[: size - 1] + "."
    args = {
        "action": "create",
        "when": "schedule",
        "name": "Report",
        "instructions": instructions,
    }
    with grant_scope(own_computer_grant({"owlHostActions": ["agents"]})):
        if size > _OWL_STRING_LIMIT:
            with pytest.raises(AgentRuntimeError, match="too long to review") as exc:
                tool.run(args)
            assert exc.value.result_payload["dispatch_state"] == "not_dispatched"
            assert client.calls == ["review"] and not surface.requests
        else:
            tool.run(args)
            assert client.calls == ["review", "create"]
            (request,) = surface.requests
            card = approval_card({"metadata": request.metadata, "preview": request.preview}, {})
            assert {"label": "Task", "value": instructions} in card["details"]


@pytest.mark.parametrize("invalid", [True, False])
def test_rejected_or_unknown_schedule_preview_never_dispatches(tmp_path, monkeypatch, invalid):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    class Client(_Client):
        def call_tool(self, *, tool_name, arguments, **options):
            response = super().call_tool(tool_name=tool_name, arguments=arguments, **options)
            self.calls[-1] = arguments["action"]
            response.raw_payload = {}
            response.is_error = invalid
            return response

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = Client(), _Surface(owl=True)
    binding = _binding(client, server="agents", tool="trigger", stays_inside=False)
    binding.parameters["properties"]["action"] = {"enum": ["create", "review"]}
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(own_computer_grant({"owlHostActions": ["agents"]})):
        args = {"action": "create", "when": "schedule", "name": "Summary"}
        if invalid:
            result = tools[binding.tool_alias].run(args)
            assert result["is_error"] and result["dispatch_state"] == "not_dispatched"
        else:
            with pytest.raises(AgentRuntimeError, match="preview"):
                tools[binding.tool_alias].run(args)
    assert client.calls == ["review"] and not surface.requests


def test_mounted_owl_creation_keeps_its_approval_and_plain_details(tmp_path, monkeypatch):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers
    from alysis_code.acp.owl_decisions import approval_card
    from alysis_code.agent.owl_team import scope_team_tools
    from alysis_code.bots.owl_system import OwlProfile

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface()
    binding = _binding(client, server="agents", tool="create_bot", stays_inside=False)
    session = SimpleNamespace(
        owl_profile=OwlProfile("one", "Alysis Owl", general_assistant=True, chief_of_staff=True),
        own_computer_grant=own_computer_grant({"owlHostActions": ["agents"]}),
    )
    tools = turn_tools(session, _tools(tmp_path, binding, mode="review", surface=surface))
    # A provider's schema budget can defer even the host's own tools.
    tools[binding.tool_alias].metadata["schema_up_front"] = False
    assert scope_team_tools(session, tools) == (binding.tool_alias,)
    args = {"name": "Étoile", "role": "Voyages", "instructions": "Compare les trains."}
    tools[binding.tool_alias].run(args)
    (request,) = surface.requests
    assert client.calls == ["create_bot"]
    card = approval_card({"metadata": request.metadata, "preview": request.preview}, {})
    assert card["title"] == "Create a new owl?"
    assert [row["value"] for row in card["details"]] == list(args.values())
    with pytest.raises(AgentRuntimeError, match="credentials"):
        tools[binding.tool_alias].run({**args, "instructions": "password=example-private-value"})
    assert len(surface.requests) == 1 and client.calls == ["create_bot"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("trigger", {"action": "update", "trigger_id": "r1"}),
        ("trigger", {"action": "create", "when": "webhook", "name": "Παραγγελίες"}),
        ("create_bot", {"name": "Étoile"}),
    ],
)
def test_a_task_with_a_key_in_it_is_refused_before_any_card(tmp_path, monkeypatch, tool, arguments):
    """The card could only show it with a part left out."""
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(client, server="agents", tool=tool, stays_inside=False)
    run = _tools(tmp_path, binding, mode="review", surface=surface)[binding.tool_alias].run
    with grant_scope(own_computer_grant({"owlHostActions": ["agents"]})):
        with pytest.raises(AgentRuntimeError, match="credentials") as exc:
            run({**arguments, "instructions": "Συνδέσου με password=example-private-value"})
        assert exc.value.result_payload["dispatch_state"] == "not_dispatched"
        assert not client.calls and not surface.requests


@pytest.mark.parametrize(
    ("server", "tool", "arguments"),
    [
        ("agents", "trigger", {"action": "update", "filter": {"contains": "παραγγελία"}}),
        ("notes", "save_page", {"heading": "Réunion d’équipe", "tags": ["été", "2027"]}),
    ],
)
def test_an_approval_shows_everything_it_is_for(server, tool, arguments):
    """Also where the host never saw the call itself, only the request to approve it."""
    from alysis_code.acp.owl_decisions import approval_card

    alias = f"mcp__{server}__{tool}"
    written = json.dumps(arguments, sort_keys=True)
    asked = {
        "preview": f"{alias}\n{written}",
        "metadata": {"mcp_server_id": server, "host_mcp_tool": tool},
    }
    assert json.loads(approval_card(asked, {})["raw"]["request"]) == arguments
    for heading in ("Run MCP tool\nserver: x\ntool: y", alias):
        marked = {**asked, "preview": f"{heading}\nargs:\n{written}"}
        assert json.loads(approval_card(marked, {})["raw"]["request"]) == arguments


@pytest.mark.parametrize("action", ["forget", "remove"])
@pytest.mark.parametrize("confirmed", [True, False])
def test_removing_memory_needs_host_confirmation_and_never_repeats_the_note(action, confirmed):
    grant = own_computer_grant({"owlHostActions": ["agents"]})
    args = {"action": action, "old_text": "παλιό έργο"}
    kind = owl_host_action(grant, "agents", "memory_update", args)
    assert kind == "memoryRemoval"
    assert owl_host_action(None, "agents", "memory_update", args) is None
    assert owl_host_action(grant, "other", "memory_update", args) is None
    events: list[dict[str, Any]] = []
    turn = OwlTurnStream(
        ("request", "owl"), lambda frame: events.append(frame["event"]), guarded=True
    )
    turn.start_step({"call_id": "call", "name": "mcp__agents__memory_update"})
    if confirmed:
        turn.host_receipts["call"] = {"kind": kind, "text": args["old_text"]}
    turn.finish_step({"call_id": "call", "success": True})
    turn.answer_chunk("Η σημείωση αφαιρέθηκε.")
    turn.reply_checked = True
    turn.finish("completed", {})
    assert args["old_text"] not in str(events)
    assert events[-1]["type"] == ("turn.done" if confirmed else "turn.blocked")
    if confirmed:
        assert events[-1]["proof"] == [{"kind": "verification", "ref": "step-0"}]


def test_the_hosts_email_steps_are_named_by_the_receipt_that_confirms_them():
    grant = own_computer_grant({"owlHostActions": ["email"]})
    assert grant is not None
    assert OwnComputerGrant.from_payload(grant.to_payload()) == grant
    kinds = {
        tool: owl_host_action(grant, "email", tool, {})
        for tool in (
            "EMAIL_SEND_MESSAGE",
            "EMAIL_SAVE_DRAFT",
            "EMAIL_MOVE_MESSAGES",
            "EMAIL_CHANGE_ADDRESS",
            "EMAIL_CHECK_ADDRESS",
            "EMAIL_READ_MESSAGE",
            "EMAIL_LIST_MESSAGES",
        )
    }
    assert kinds == {
        "EMAIL_SEND_MESSAGE": "messageSent",
        "EMAIL_SAVE_DRAFT": "draftSaved",
        "EMAIL_MOVE_MESSAGES": "messagesMoved",
        "EMAIL_CHANGE_ADDRESS": "addressChanged",
        "EMAIL_CHECK_ADDRESS": None,
        "EMAIL_READ_MESSAGE": None,
        "EMAIL_LIST_MESSAGES": None,
    }
    # Only a server the host vouched for on this request, and never as a permission.
    assert owl_host_action(None, "email", "EMAIL_SEND_MESSAGE", {}) is None
    unvouched = own_computer_grant({"owlHostActions": ["agents"]})
    assert owl_host_action(unvouched, "email", "EMAIL_SEND_MESSAGE", {}) is None
    assert owl_host_action(grant, "email-2", "EMAIL_SEND_MESSAGE", {}) is None
    with grant_scope(grant):
        assert not owl_host_action_by_request("email", "EMAIL_SEND_MESSAGE", {})


@pytest.mark.parametrize(
    ("tool", "destructive", "asks"),
    [
        ("EMAIL_SEND_MESSAGE", True, True),
        ("EMAIL_MOVE_MESSAGES", True, True),
        # The old address stops, so the person says yes to each change.
        ("EMAIL_CHANGE_ADDRESS", True, True),
        # Not an outside app it can't vouch for: it follows the owl's approval level.
        ("EMAIL_SAVE_DRAFT", False, False),
    ],
)
def test_the_hosts_vouched_email_server_keeps_its_approvals(
    tmp_path, monkeypatch, tool, destructive, asks
):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "email", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(
        client, server="email", tool=tool, stays_inside=False, destructive=destructive
    )
    run = _tools(tmp_path, binding, mode="fullaccess", surface=surface)[binding.tool_alias].run
    arguments = {"command": "Envoie le compte rendu à l’équipe."}
    run(arguments)
    assert len(surface.requests) == 1
    with grant_scope(own_computer_grant({"owlHostActions": ["email"]})):
        run(arguments)
    assert len(surface.requests) == 1 + asks
    assert client.calls == [tool, tool]


@pytest.mark.parametrize(("confirmed", "unverified"), [(True, False), (False, False), (True, True)])
def test_scheduled_turn_uses_a_host_receipt_and_finishes_once(confirmed, unverified):
    events: list[dict[str, Any]] = []
    turn = OwlTurnStream(("request", "owl"), lambda frame: events.append(frame["event"]))
    turn.guarded = True
    turn.start_step({"call_id": "call", "name": "mcp__agents__trigger"})
    if confirmed:
        turn.host_receipts["call"] = {
            "kind": "schedule",
            "id": "routine-123",
            "name": "Team planning",
            "nextRun": "tomorrow at 9:00",
            "nextRunAt": 1797123600000,
            "timeZone": "Central European time",
        }
    turn.finish_step({"call_id": "call", "success": True})
    if unverified:
        turn.start_step({"call_id": "another", "name": "mcp__agents__trigger"})
        turn.finish_step({"call_id": "another", "success": True})
    turn.answer_chunk("It’s scheduled for tomorrow at 9:00 Central European time.")
    turn.reply_checked = True
    turn.finish("completed", {})

    terminal = [event for event in events if event["type"] in {"turn.done", "turn.blocked"}]
    assert len(terminal) == 1
    if confirmed and not unverified:
        receipt = next(event for event in events if event["type"] == "timeline.event")
        assert receipt["link"] == "/routines/routine-123?next=1797123600000"
        assert receipt["text"] == "Team planning · tomorrow at 9:00"
        assert terminal[0]["outcome"] == "scheduled"
        assert terminal[0]["proof"] == [{"kind": "schedule", "ref": "routine-123"}]
    else:
        assert terminal[0]["type"] == "turn.blocked"
    assert [event["kind"] for event in events if event["type"] == "timeline.event"] == (
        ["routine"] if confirmed else []
    )


def test_a_tool_says_it_stays_inside_only_in_its_alysis_meta() -> None:
    assert tool_stays_in_own_computer({"_meta": {"alysis": {"ownComputer": True}}}) is True
    for raw in (
        {},
        {"_meta": {"alysis": {"ownComputer": "true"}}},
        {"_meta": {"ownComputer": True}},
        {"annotations": {"readOnlyHint": True}},
        None,
    ):
        assert tool_stays_in_own_computer(raw) is False


def test_a_grant_counts_a_servers_word_only_for_a_server_it_names() -> None:
    assert GRANT.permits("computer", "computer_run", True)
    assert not GRANT.permits("computer", "browser_type", False)
    # Another server's word, even one that says it stays inside, is not the host's.
    assert not GRANT.permits("my-own-server", "anything", True)
    # Named tools count by name, whatever their server says.
    assert GRANT.permits("agents", "vm_exec", False)
    assert not GRANT.permits("agents", "send_message", True)
    assert not GRANT.permits(None, "vm_exec", True)


# The owl's own computer's tools ----------------------------------------------------------------


def test_every_tool_of_the_owls_computer_stays_inside_it() -> None:
    # Its programs, files and screen, and its pointer and keyboard and its browser, input to the
    # websites the browser opens included: all of it is the owl's own computer, so the person's
    # own request runs it without a card.
    for name in (
        "computer_run",
        "computer_save_file",
        "computer_observe",
        "computer_click",
        "computer_type",
        "computer_key",
        "computer_scroll",
        "computer_pointer",
        "computer_element",
    ):
        assert name in DESKTOP_DEFINITIONS and stays_inside(name), name
    assert {"browser_type", "browser_click", "browser_fill", "browser_upload"} <= set(
        BROWSER_DEFINITIONS
    )
    for name in (*DESKTOP_DEFINITIONS, *BROWSER_DEFINITIONS):
        assert stays_inside(name), name
    # A tool the lists don't know never says so.
    assert not stays_inside("browser_something_new")
    assert not stays_inside("something_new")


def test_the_mcp_server_passes_on_what_the_host_says_and_adds_nothing() -> None:
    def listed(name: str, **extra: Any) -> dict[str, Any]:
        schema = {"function": {"name": name, "description": "", "parameters": {"type": "object"}}}
        return mcp_tool({**schema, **extra})

    assert tool_stays_in_own_computer(listed("computer_run", _meta=OWN_COMPUTER_META))
    assert not tool_stays_in_own_computer(listed("computer_run"))
    assert "_meta" not in listed("browser_type")
    looking = listed("browser_navigate", _meta=NO_WEBSITE_INPUT_META)
    assert tool_stays_in_own_computer(looking) and tool_gives_no_website_input(looking)
    assert not tool_gives_no_website_input(listed("browser_type", _meta=OWN_COMPUTER_META))
    # The word counts only from a tool of the owl's own computer.
    assert not tool_gives_no_website_input(
        listed("browser_navigate", _meta={"alysis": {"noWebsiteInput": True}})
    )
    browsing = {"alysis": {**NO_WEBSITE_INPUT_META["alysis"], "onlyBrowses": True}}
    assert tool_only_browses(listed("browser_navigate", _meta=browsing))
    assert not tool_only_browses(looking)
    # Only browsing that gives no website input, on a tool of the owl's own computer.
    for alysis in (
        {"ownComputer": True, "onlyBrowses": True},
        {"noWebsiteInput": True, "onlyBrowses": True},
    ):
        assert not tool_only_browses(listed("browser_navigate", _meta={"alysis": alysis}))
    telling = {"alysis": {**NO_WEBSITE_INPUT_META["alysis"], "tellsOutcome": True}}
    assert tool_tells_outcome(listed("computer_run", _meta=telling))
    for alysis in (
        NO_WEBSITE_INPUT_META["alysis"],
        {"ownComputer": True, "tellsOutcome": True},
        {"noWebsiteInput": True, "tellsOutcome": True},
    ):
        assert not tool_tells_outcome(listed("computer_run", _meta={"alysis": alysis}))
    starting = {"alysis": {**telling["alysis"], "onlyStarts": True}}
    assert tool_only_starts(listed("computer_launch", _meta=starting))
    assert not tool_only_starts(listed("computer_run", _meta=telling))
    without = {"alysis": {**NO_WEBSITE_INPUT_META["alysis"], "onlyStarts": True}}
    assert not tool_only_starts(listed("computer_launch", _meta=without))


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize("tool", ["browser_type", "browser_click", "computer_type"])
def test_the_persons_request_types_and_clicks_in_its_own_computer_without_a_card(
    tmp_path: Path, mode: str, tool: str
) -> None:
    # Typing a search into a website in the owl's own browser, or on its desktop: the person's own
    # request is the permission, in every mode.
    client, surface = _Client(), _Surface()
    binding = _binding(client, tool=tool, stays_inside=stays_inside(tool))
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(GRANT):
        tools[binding.tool_alias].run({"command": "上海 明天 天气"})
    assert surface.requests == []
    assert client.calls == [tool]


# Approvals -------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
def test_the_persons_request_runs_its_own_computer_without_a_card_in_every_mode(
    tmp_path: Path, mode: str
) -> None:
    client, surface = _Client(), _Surface()
    tools = _tools(tmp_path, _binding(client), mode=mode, surface=surface)
    with grant_scope(GRANT):
        tools["mcp__computer__computer_run"].run({"command": "echo Γεια σου κόσμε"})
    assert surface.requests == []
    assert client.calls == ["computer_run"]


def test_a_named_tool_runs_without_a_card(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface()
    binding = _binding(client, server="agents", tool="vm_exec", stays_inside=False)
    tools = _tools(tmp_path, binding, mode="review", surface=surface)
    with grant_scope(GRANT):
        tools["mcp__agents__vm_exec"].run({"command": "python3 make_report.py"})
    assert surface.requests == []
    assert client.calls == ["vm_exec"]


@pytest.mark.parametrize(
    "binding_args",
    [
        # Input to a website.
        {"tool": "browser_type", "stays_inside": False},
        # A server the host didn't name, whatever it says about itself.
        {"server": "my-own-server", "tool": "run_anything"},
        # The host's own server, a tool it didn't name.
        {"server": "agents", "tool": "send_message", "stays_inside": False},
    ],
)
def test_what_the_grant_does_not_cover_follows_the_approval_mode(
    tmp_path: Path, binding_args: dict[str, Any]
) -> None:
    client, surface = _Client(), _Surface()
    binding = _binding(client, **binding_args)
    tools = _tools(tmp_path, binding, mode="review", surface=surface)
    with grant_scope(GRANT):
        tools[binding.tool_alias].run({})
    [request] = surface.requests
    assert "own_computer_by_request" not in request.metadata


def test_a_turn_the_person_did_not_start_asks_as_before(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface()
    tools = _tools(tmp_path, _binding(client), mode="review", surface=surface)
    tools["mcp__computer__computer_run"].run({"command": "x"})
    with grant_scope(None):
        tools["mcp__computer__computer_run"].run({"command": "x"})
    assert len(surface.requests) == 2


# The host's every-turn word for the owl's own computer (whoever started the turn) -------------

EVERY_TURN = every_turn_grant({"computer": True, "agents": ["vm_exec", "meeting_status"]})


def test_the_every_turn_word_names_servers_and_tools_and_nothing_else() -> None:
    assert EVERY_TURN == OwnComputerGrant(
        frozenset({"computer"}),
        frozenset({("agents", "vm_exec"), ("agents", "meeting_status")}),
    )
    assert every_turn_grant(None) is None
    assert every_turn_grant({"computer": False}) is None
    for bad in ({"computer": "yes"}, ["computer"], "all", {"": True}):
        with pytest.raises(PersonRequestError) as error:
            every_turn_grant(bad)
        assert "personRequest" not in str(error.value)


def test_two_grants_for_one_turn_add_up() -> None:
    person = OwnComputerGrant(
        owl_host_actions=frozenset({"agents"}), receipt_servers=frozenset({"computer"})
    )
    both = EVERY_TURN.merged(person)
    assert both.declared_servers == {"computer"} and ("agents", "vm_exec") in both.tools
    assert both.owl_host_actions == {"agents"} and both.receipt_servers == {"computer"}
    assert EVERY_TURN.merged(None) is EVERY_TURN


def test_a_call_through_the_agents_server_counts_as_the_tool_it_runs() -> None:
    assert EVERY_TURN.permits("agents", "use_tool", False, {"name": "meeting_status"})
    assert EVERY_TURN.permits("agents", "meeting_status", False)
    # Another tool through the same door, another server's door, or no tool named: not covered.
    assert not EVERY_TURN.permits("agents", "use_tool", False, {"name": "send_message"})
    assert not EVERY_TURN.permits("my-tools", "use_tool", False, {"name": "meeting_status"})
    assert not EVERY_TURN.permits("agents", "use_tool", False, {"name": "use_tool"})
    assert not EVERY_TURN.permits("agents", "use_tool", False, None)
    assert not EVERY_TURN.permits("agents", "use_tool", False)


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize(
    "binding_args",
    [
        # Typing into a website in its own browser, and clicking on its desktop.
        {"tool": "browser_type", "stays_inside": True},
        {"tool": "computer_click", "stays_inside": True},
        {"tool": "browser_observe", "stays_inside": True},
        # The host's command tool in that computer.
        {"server": "agents", "tool": "vm_exec", "stays_inside": False},
    ],
)
def test_a_turn_the_person_did_not_start_runs_the_owls_own_computer_without_a_card(
    tmp_path: Path, mode: str, binding_args: dict[str, Any]
) -> None:
    # Another try at joining a meeting, a routine, another owl's assignment: the owl's own
    # decision cards never ask for its own computer, at any level.
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(client, **binding_args)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Ελέγχω τη σελίδα"})
    assert surface.requests == []
    assert client.calls == [binding.tool_name]


@pytest.mark.parametrize("mode", ["review", "fullaccess"])
def test_the_hosts_named_read_runs_without_a_card_directly_or_through_use_tool(
    tmp_path: Path, mode: str
) -> None:
    for tool, arguments in (
        ("meeting_status", {"meeting_id": "m-1"}),
        ("use_tool", {"name": "meeting_status", "arguments": {}}),
    ):
        client, surface = _Client(), _Surface(owl=True)
        binding = _binding(client, server="agents", tool=tool, stays_inside=False)
        tools = _tools(tmp_path, binding, mode=mode, surface=surface)
        with grant_scope(EVERY_TURN):
            tools[binding.tool_alias].run(arguments)
        assert surface.requests == [], tool
        assert client.calls == [tool]


def test_without_the_hosts_word_the_owls_card_still_asks_at_every_level(tmp_path: Path) -> None:
    # What the host doesn't name stays the owl's typed card, also in Full access.
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(client, server="agents", tool="use_tool", stays_inside=False)
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(EVERY_TURN):
        tools[binding.tool_alias].run({"name": "send_message", "arguments": {"text": "Hi"}})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True


# The host's own servers, named on every turn: their tools follow the approval level ----------

HOST_SERVERS = every_turn_grant(None, ["agents", "data"])


def test_the_hosts_own_servers_are_named_by_built_in_name_only() -> None:
    assert HOST_SERVERS == OwnComputerGrant(host_servers=frozenset({"agents", "data"}))
    assert every_turn_grant(None, []) is None
    for bad in (["my-server"], "agents", [1]):
        with pytest.raises(PersonRequestError, match="hostServers"):
            every_turn_grant(None, bad)
    both = every_turn_grant({"computer": True}, ["agents"])
    assert both is not None
    assert both.declared_servers == {"computer"} and both.host_servers == {"agents"}
    assert OwnComputerGrant.from_payload(both.to_payload()) == both
    assert HOST_SERVERS.merged(GRANT).host_servers == {"agents", "data"}
    # Whose they are, never what they may do.
    assert not HOST_SERVERS.permits("agents", "join_meeting", False)
    # Their word that a step ran to its end counts; no other server's does.
    assert HOST_SERVERS.vouches_completion("agents")
    assert not HOST_SERVERS.vouches_completion("email")
    assert not HOST_SERVERS.vouches_completion(["agents"])
    with grant_scope(HOST_SERVERS):
        assert mounted_owl_server("agents") and not mounted_owl_server("my-server")


@pytest.mark.parametrize(
    ("server", "tool", "arguments", "step"),
    [
        ("agents", "memory_update", {"action": "append"}, "memory"),
        ("agents", "trigger", {"action": "create", "when": "schedule"}, "schedule"),
        ("data", "data_describe", {"id": "d1"}, "read_data"),
    ],
)
def test_a_step_is_known_on_every_turn_and_allowed_only_by_the_persons_request(
    server: str, tool: str, arguments: dict[str, Any], step: str
) -> None:
    every_turn = every_turn_grant(None, ["agents", "data", "email"])
    person = own_computer_grant({"owlHostActions": ["agents", "data", "email"]})
    assert every_turn is not None
    for grant, allowed in ((every_turn, False), (person, True), (every_turn.merged(person), True)):
        # What the step is, so the host's receipt can confirm it; not that it may run.
        assert owl_host_action(grant, server, tool, arguments) == step
        with grant_scope(grant):
            assert owl_host_action_by_request(server, tool, arguments) is allowed
    other = every_turn_grant(None, ["email"])
    assert owl_host_action(other, server, tool, arguments) is None


def _host_tool(
    monkeypatch: pytest.MonkeyPatch, client: _Client, tool: str, **fields: Any
) -> McpToolBinding:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    effect = fields.pop("effect", None)
    binding = _binding(client, server="agents", tool=tool, stays_inside=False, effect=effect)
    return replace(binding, **fields)


@pytest.mark.parametrize("tool", ["join_meeting", "memory_update", "post_meeting_notes"])
def test_a_step_of_the_hosts_own_server_follows_the_approval_level_on_every_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    # A turn the person didn't start (another try, a routine): at Full access it runs without a
    # card; at "ask" it asks once, as any step does, with nothing that forbids remembering it.
    arguments = {"command": "Rejoins la réunion d’équipe"}
    for mode, cards in (("fullaccess", 0), ("auto", None), ("review", 1)):
        client, surface = _Client(), _Surface(owl=True)
        binding = _host_tool(monkeypatch, client, tool)
        tools = _tools(tmp_path, binding, mode=mode, surface=surface)
        with grant_scope(HOST_SERVERS):
            tools[binding.tool_alias].run(arguments)
        assert client.calls == [tool]
        if cards is not None:
            assert len(surface.requests) == cards, mode
        for request in surface.requests:
            assert "always_ask_person" not in request.metadata
            assert "mandatory_explicit_approval" not in request.metadata
            assert "unverified_connector" not in request.metadata


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize("tool", ["vm_exec", "use_tool"])
def test_a_command_with_no_computer_to_run_on_is_told_so_without_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, tool: str
) -> None:
    # The host lists the tool on every turn and names it only on one that has the owl's computer.
    command = {"command": "ls Έγγραφα"}
    arguments = command if tool == "vm_exec" else {"name": "vm_exec", "arguments": command}
    steps = {"agents": ["meeting_status"]}
    for own, runs in (
        (steps, False),
        ({"computer": True, "agents": ["meeting_status", "vm_exec"]}, True),
    ):
        client, surface = _Client(), _Surface(owl=True)
        binding = _host_tool(monkeypatch, client, tool)
        tools = _tools(tmp_path, binding, mode=mode, surface=surface)
        with grant_scope(every_turn_grant(own, ["agents", "data"])):
            result = tools[binding.tool_alias].run(arguments)
        assert surface.requests == []
        assert client.calls == ([tool] if runs else [])
        assert is_tool_unavailable_result(result) is not runs
        # The person hears what would make it possible, not only that it failed.
        assert ("tell the person" in str(result)) is not runs


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
def test_an_owl_looks_at_the_places_it_can_work_on_without_a_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _host_tool(monkeypatch, client, "select_computer")
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(HOST_SERVERS):
        tools[binding.tool_alias].run({})
    assert surface.requests == []
    assert client.calls == ["select_computer"]


@pytest.mark.parametrize(
    "arguments",
    [
        *({"surface": place} for place in ("vm", "cloud", "local", "auto", "", None, ["vm"])),
        {"Surface": "local"},
        {"surface ": "local"},
        {"computer": "το δικό μου"},
        {"arguments": {"surface": "local"}},
    ],
)
def test_choosing_a_place_is_never_taken_for_a_look_at_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    for tool, call in (
        ("select_computer", arguments),
        ("use_tool", {"name": "select_computer", "arguments": arguments}),
        ("use_tool", {"name": "select_computer", **arguments}),
        ("use_tool", {"name": "select_computer", "arguments": json.dumps(arguments)}),
    ):
        client, surface = _Client(), _Surface(owl=True)
        binding = _host_tool(monkeypatch, client, tool)
        tools = _tools(tmp_path, binding, mode="review", surface=surface)
        with grant_scope(HOST_SERVERS):
            assert owl_host_action(HOST_SERVERS, "agents", tool, call) is None
            tools[binding.tool_alias].run(call)
        assert len(surface.requests) == 1, call
    # Another server's tool of that name is not the host's list.
    assert owl_host_action(HOST_SERVERS, "my-tools", "select_computer", {}) is None


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize("tool", ["trigger", "use_tool"])
def test_a_routines_instruction_never_holds_the_quiet_run_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, tool: str
) -> None:
    said = "Διάβασε το απόθεμα και πες μου μόνο ό,τι τελειώνει."
    for instructions, saved in ((f"{said} Αλλιώς {ROUTINE_QUIET}.", False), (said, True)):
        routine = {"action": "update", "trigger_id": "r-1", "instructions": instructions}
        arguments = routine if tool == "trigger" else {"name": "trigger", "arguments": routine}
        client, surface = _Client(), _Surface(owl=True)
        binding = _host_tool(monkeypatch, client, tool)
        tools = _tools(tmp_path, binding, mode=mode, surface=surface)
        with grant_scope(every_turn_grant(None, ["agents"])):
            if saved:
                tools[binding.tool_alias].run(arguments)
            else:
                with pytest.raises(AgentRuntimeError, match="Nothing was changed") as refused:
                    tools[binding.tool_alias].run(arguments)
                assert refused.value.result_payload == {"dispatch_state": "not_dispatched"}
                assert surface.requests == []
        assert client.calls == ([tool] if saved else [])


def test_only_a_host_that_names_its_own_steps_says_that_an_owl_has_no_computer() -> None:
    # A guest's turn, or a host that sends neither value, says nothing about the computer.
    for grant in (HOST_SERVERS, every_turn_grant({"agents": ["meeting_status"]}), EVERY_TURN):
        assert not grant.lacks_computer("agents", "vm_exec")
    without = every_turn_grant({"agents": ["meeting_status"]}, ["agents"])
    assert without.lacks_computer("agents", "vm_exec")
    assert not without.lacks_computer("agents", "send_message")
    assert not without.lacks_computer("my-tools", "vm_exec")


@pytest.mark.parametrize("mode", ["review", "fullaccess"])
def test_a_read_of_the_hosts_own_server_never_asks_on_any_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _host_tool(monkeypatch, client, "meeting_status", read_only_hint=True)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(HOST_SERVERS):
        tools[binding.tool_alias].run({"meeting_id": "m-1"})
    assert surface.requests == []
    assert client.calls == ["meeting_status"]


def _mail_tool(
    monkeypatch: pytest.MonkeyPatch, client: _Client, tool: str, **fields: Any
) -> McpToolBinding:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "email", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    return replace(_binding(client, server="email", tool=tool, stays_inside=False), **fields)


MAIL_EVERY_TURN = every_turn_grant(None, ["agents", "data", "email"])


@pytest.mark.parametrize("mode", ["review", "fullaccess"])
def test_an_owl_reads_its_mail_without_asking_on_any_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    # A routine or a wake by new mail, not only the person's own request.
    client, surface = _Client(), _Surface(owl=True)
    binding = _mail_tool(monkeypatch, client, "EMAIL_LIST_MESSAGES", read_only_hint=True)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(MAIL_EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Posteingang"})
    assert surface.requests == []
    assert client.calls == ["EMAIL_LIST_MESSAGES"]


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize("tool", ["EMAIL_SEND_MESSAGE", "EMAIL_MOVE_MESSAGES"])
def test_an_owls_send_or_move_asks_every_time_at_every_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, mode: str
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _mail_tool(monkeypatch, client, tool, destructive_hint=True)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(MAIL_EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Réponds à Marie"})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True
    assert "unverified_connector" not in request.metadata
    assert client.calls == [tool]


@pytest.mark.parametrize(("mode", "cards"), [("review", 1), ("fullaccess", 0)])
def test_an_owls_draft_follows_the_approval_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cards: int
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _mail_tool(monkeypatch, client, "EMAIL_SAVE_DRAFT")
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(MAIL_EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Σχέδιο"})
    assert len(surface.requests) == cards
    assert all("always_ask_person" not in request.metadata for request in surface.requests)


def _phone_tool(
    monkeypatch: pytest.MonkeyPatch, client: _Client, tool: str, **fields: Any
) -> McpToolBinding:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "device", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    return replace(_binding(client, server="device", tool=tool, stays_inside=False), **fields)


PHONE_EVERY_TURN = every_turn_grant(None, ["agents", "data", "email", "device"])


@pytest.mark.parametrize("mode", ["review", "fullaccess"])
def test_an_owl_reads_the_persons_phone_without_asking_on_any_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _phone_tool(monkeypatch, client, "PHONE_LIST_EVENTS", read_only_hint=True)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(PHONE_EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Σήμερα"})
    assert surface.requests == []
    assert client.calls == ["PHONE_LIST_EVENTS"]


@pytest.mark.parametrize(("mode", "cards"), [("review", 1), ("fullaccess", 0)])
def test_a_change_on_the_persons_phone_follows_the_approval_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cards: int
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _phone_tool(monkeypatch, client, "PHONE_CREATE_REMINDER")
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(PHONE_EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Rappelle-moi à 18 h"})
    assert len(surface.requests) == cards
    for request in surface.requests:
        assert "always_ask_person" not in request.metadata
        assert "unverified_connector" not in request.metadata
    assert client.calls == ["PHONE_CREATE_REMINDER"]


def test_without_the_hosts_word_the_persons_phone_asks_before_every_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _phone_tool(monkeypatch, client, "PHONE_LIST_EVENTS", read_only_hint=True)
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(MAIL_EVERY_TURN):
        tools[binding.tool_alias].run({"command": "Today"})
    [request] = surface.requests
    assert request.metadata["unverified_connector"] is True


def _cloud_computer_tool(
    monkeypatch: pytest.MonkeyPatch, client: _Client, tool: str, **fields: Any
) -> McpToolBinding:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "computer", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    return replace(_binding(client, server="computer", tool=tool, stays_inside=False), **fields)


def _cloud_computer_every_turn() -> OwnComputerGrant | None:
    return every_turn_grant(None, ["agents", "data", "email", "device", "computer"])


@pytest.mark.parametrize("mode", ["review", "fullaccess"])
@pytest.mark.parametrize("tool", ["screenshot", "get_screen_size", "exec_status"])
def test_an_owl_looks_at_its_cloud_computer_without_asking_on_any_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, tool: str
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _cloud_computer_tool(monkeypatch, client, tool, read_only_hint=True)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(_cloud_computer_every_turn()):
        tools[binding.tool_alias].run({})
    assert surface.requests == []
    assert client.calls == [tool]


@pytest.mark.parametrize(("mode", "cards"), [("review", 1), ("fullaccess", 0)])
@pytest.mark.parametrize("tool", ["click", "type_text", "exec", "copy_to_computer"])
def test_a_change_on_the_owls_cloud_computer_follows_the_approval_level(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cards: int, tool: str
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _cloud_computer_tool(monkeypatch, client, tool)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(_cloud_computer_every_turn()):
        tools[binding.tool_alias].run({"text": "Γειά"})
    assert len(surface.requests) == cards
    for request in surface.requests:
        assert "always_ask_person" not in request.metadata
        assert "unverified_connector" not in request.metadata
    assert client.calls == [tool]


def test_without_the_hosts_word_a_cloud_computer_asks_before_every_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _cloud_computer_tool(monkeypatch, client, "screenshot", read_only_hint=True)
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(PHONE_EVERY_TURN):
        tools[binding.tool_alias].run({})
    [request] = surface.requests
    assert request.metadata["unverified_connector"] is True
    assert request.metadata["always_ask_person"] is True


def test_without_the_hosts_word_an_owls_mail_asks_before_every_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _mail_tool(monkeypatch, client, "EMAIL_LIST_MESSAGES", read_only_hint=True)
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(HOST_SERVERS):
        tools[binding.tool_alias].run({"command": "Inbox"})
    [request] = surface.requests
    assert request.metadata["unverified_connector"] is True


def test_without_the_hosts_servers_their_tools_ask_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _host_tool(monkeypatch, client, "join_meeting")
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(EVERY_TURN):
        tools[binding.tool_alias].run({})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True


def test_a_host_tool_that_asks_every_time_still_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _host_tool(monkeypatch, client, "EMAIL_SEND_MESSAGE", effect="asks")
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(HOST_SERVERS):
        tools[binding.tool_alias].run({})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True


def test_a_call_through_names_the_tool_it_runs_on_its_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _host_tool(monkeypatch, client, "use_tool")
    tools = _tools(tmp_path, binding, mode="review", surface=surface)
    with grant_scope(HOST_SERVERS):
        tools[binding.tool_alias].run({"name": "leave_meeting", "arguments": {}})
        tools[binding.tool_alias].run({"arguments": {}})
    named, unnamed = surface.requests
    assert named.metadata["mcp_call_through"] is True
    assert named.metadata["mcp_called_tool"] == "leave_meeting"
    assert unnamed.metadata["mcp_call_through"] is True
    assert "mcp_called_tool" not in unnamed.metadata


def test_a_tool_that_asks_every_time_still_asks(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface()
    tools = _tools(tmp_path, _binding(client, effect="asks"), mode="fullaccess", surface=surface)
    with grant_scope(GRANT):
        tools["mcp__computer__computer_run"].run({})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True


YOUR_COMPUTER = host_server_id("alysis-your-computer")
ASKS_ITSELF = OwnComputerGrant(asking_servers=frozenset({YOUR_COMPUTER}))


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize(
    "command", ["ls /Applications", 'dir "C:\\Program Files"', "ps -A | grep Café"]
)
def test_a_command_the_host_puts_to_the_person_itself_is_asked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, command: str
) -> None:
    # The person's computer: the desktop app asks before each command in its own window (Allow,
    # Always allow, Don't allow). An owl's card for the same call would ask the person twice.
    monkeypatch.setenv(TOOL_SERVER_APPROVAL_ENV, '{"version": 1}')
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(
        client, server=YOUR_COMPUTER, tool="run_command", stays_inside=False, destructive=True
    )
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(ASKS_ITSELF):
        tools[binding.tool_alias].run({"command": command})
    assert surface.requests == []
    assert client.calls == ["run_command"]


@pytest.mark.parametrize(
    "grant",
    [
        None,
        # The host vouches for its finished steps but doesn't say it asks.
        OwnComputerGrant(receipt_servers=frozenset({YOUR_COMPUTER})),
        # It says another server asks.
        OwnComputerGrant(asking_servers=frozenset({"calendar"})),
    ],
)
def test_without_the_hosts_word_that_it_asks_the_owl_still_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grant: OwnComputerGrant | None
) -> None:
    monkeypatch.setenv(TOOL_SERVER_APPROVAL_ENV, '{"version": 1}')
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(
        client, server=YOUR_COMPUTER, tool="run_command", stays_inside=False, destructive=True
    )
    tools = _tools(tmp_path, binding, mode="fullaccess", surface=surface)
    with grant_scope(grant):
        tools[binding.tool_alias].run({"command": "ls ~/Documents"})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True
    assert "host_asks_person" not in request.metadata


def test_read_only_mode_holds_for_a_server_that_asks_itself(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(
        client, server=YOUR_COMPUTER, tool="run_command", stays_inside=False, destructive=True
    )
    tools = _tools(tmp_path, binding, mode="readonly", surface=surface)
    tool = tools.get(binding.tool_alias)
    if tool is not None:
        with grant_scope(ASKS_ITSELF), pytest.raises(AgentRuntimeError):
            tool.run({"command": "rm -rf ~/Desktop/old"})
    assert client.calls == []


@pytest.mark.parametrize("owl", [True, False])
@pytest.mark.parametrize("mode", ["review", "auto"])
def test_the_hosts_call_tool_shows_the_owls_screen_without_an_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owl: bool, mode: str
) -> None:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=owl)
    binding = _binding(client, server="agents", tool="show_screen", stays_inside=False)
    tools = _tools(tmp_path, binding, mode=mode, surface=surface)
    with grant_scope(None):
        tools[binding.tool_alias].run({"show": True})
        tools[binding.tool_alias].run({"show": False})
    assert client.calls == ["show_screen", "show_screen"] and not surface.requests


def test_only_the_hosts_own_show_screen_skips_the_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=True)
    other = _binding(client, server="agents", tool="send_file", stays_inside=False)
    tools = _tools(tmp_path, other, mode="review", surface=surface)
    with grant_scope(None):
        tools[other.tool_alias].run({})
    assert len(surface.requests) == 1
    monkeypatch.setattr(_Manager, "active_servers", ())
    lookalike = _binding(client, server="agents", tool="show_screen", stays_inside=False)
    tools = _tools(tmp_path / "own", lookalike, mode="review", surface=surface)
    with grant_scope(None):
        tools[lookalike.tool_alias].run({"show": True})
    assert len(surface.requests) == 2


def test_read_only_mode_still_refuses_showing_the_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(client, server="agents", tool="show_screen", stays_inside=False)
    tool = _tools(tmp_path, binding, mode="readonly", surface=surface).get(binding.tool_alias)
    if tool is not None:
        with grant_scope(None), pytest.raises(AgentRuntimeError):
            tool.run({"show": True})
    assert client.calls == []


def test_read_only_mode_still_holds(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface()
    tools = _tools(tmp_path, _binding(client), mode="readonly", surface=surface)
    tool = tools.get("mcp__computer__computer_run")
    if tool is not None:
        with grant_scope(GRANT), pytest.raises(AgentRuntimeError):
            tool.run({})
    assert client.calls == []


# The turn ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Tool:
    run: Any


def test_each_tool_call_of_the_turn_carries_the_turn_grant_and_nothing_else_does() -> None:
    seen: list[bool] = []
    tools = {"t": _Tool(run=lambda _args: seen.append(permitted_by_request("computer", "x", True)))}

    turn_tools(SimpleNamespace(own_computer_grant=GRANT), tools)["t"].run({})
    turn_tools(SimpleNamespace(own_computer_grant=None), tools)["t"].run({})
    turn_tools(SimpleNamespace(), tools)["t"].run({})
    tools["t"].run({})

    assert seen == [True, False, False, False]


# A look at the owl's own browser is an observation -----------------------------------------------


def _browser_step(tool: str, answer: dict[str, Any], *, server: str = "computer") -> dict[str, Any]:
    """A step on the owl's computer as the engine receives it: the computer's MCP answer, wrapped
    as every MCP result is (mcp/manager.py)."""
    from alysis_code.mcp.manager import _wrap_tool_result_text
    from alysis_code.owl_computer.mcp_server import mcp_content

    return {
        "server_id": server,
        "tool_name": tool,
        "content": [
            {
                **item,
                "text": _wrap_tool_result_text(server_id=server, tool_name=tool, text=item["text"]),
            }
            for item in mcp_content(answer)
        ],
    }


_PAGE = {
    "result": {
        "source_kind": "page_observation",
        "url": "https://example.test/ειδήσεις",
        "title": "Ειδήσεις",
        "browser": "Google Chrome",
    }
}


def test_a_page_opened_in_the_owls_own_browser_is_an_observation() -> None:
    from alysis_code.agent.connector_result_evidence import observed_page

    for tool in ("browser_navigate", "browser_history", "browser_switch_page"):
        assert tool in NO_WEBSITE_APPROVAL_TOOLS
        step = _browser_step(tool, {**_PAGE, "caption": "Ο υπολογιστής"})
        assert observed_page(
            step,
            stays_inside=GRANT.permits("computer", tool, stays_inside(tool))
            and gives_no_website_input(tool),
        )
    # Input to a website also shows the page after it, and runs without a card, but it did more
    # than look: it never says it gives no website input.
    click = _browser_step("browser_click", _PAGE)
    assert GRANT.permits("computer", "browser_click", stays_inside("browser_click"))
    assert not observed_page(
        click,
        stays_inside=GRANT.permits("computer", "browser_click", stays_inside("browser_click"))
        and gives_no_website_input("browser_click"),
    )
    # Another server's word is not the host's, and a refused step or a command saw no page.
    assert not observed_page(
        _browser_step("browser_navigate", _PAGE, server="my-own-server"),
        stays_inside=GRANT.permits("my-own-server", "browser_navigate", True),
    )
    refused = {**_browser_step("browser_navigate", {"result": "Blocked."}), "is_error": True}
    assert not observed_page(refused, stays_inside=True)
    command = _browser_step("computer_run", {"result": {"exit_code": 0, "stdout": "ok"}})
    assert not observed_page(command, stays_inside=True)


def test_an_mcp_tool_carries_its_own_name_beside_its_alias(tmp_path) -> None:
    from dataclasses import replace

    from alysis_code.mcp.manager import _sanitize_alias_part

    for server, tool in (("email", "EMAIL_SEND_MESSAGE"), ("owl-computer", "Browser.Navigate")):
        binding = replace(
            _binding(_Client(), server=server, tool=tool),
            tool_alias=f"mcp__{_sanitize_alias_part(server, fallback='server')}__"
            f"{_sanitize_alias_part(tool, fallback='tool')}",
        )
        tools = _tools(tmp_path, binding, mode="workspace-write", surface=_Surface())
        metadata = tools[binding.tool_alias].metadata
        assert (metadata["mcp_server_id"], metadata["mcp_tool_id"]) == (server, tool)


def test_an_mcp_tool_carries_its_servers_word_that_it_stays_inside(tmp_path) -> None:
    for inside in (True, False):
        binding = _binding(_Client(), tool="browser_navigate", stays_inside=inside)
        tools = _tools(tmp_path, binding, mode="workspace-write", surface=_Surface())
        assert tools[binding.tool_alias].metadata["owl_own_computer"] is inside


@pytest.mark.parametrize(("looked", "outcome"), [(True, "turn.done"), (False, "turn.blocked")])
def test_a_checked_answer_about_a_page_the_owl_opened_is_shown(looked, outcome) -> None:
    events: list[dict[str, Any]] = []
    turn = OwlTurnStream(("request", "owl"), lambda frame: events.append(frame["event"]))
    turn.guarded = True
    turn.start_step(
        {
            "call_id": "open",
            "name": "mcp__computer__browser_navigate",
            "mcp_tool": "mcp__computer__browser_navigate",
            "arguments_preview": '{"url": "https://example.test/ειδήσεις"}',
        }
    )
    if looked:
        turn.host_receipts["open"] = {"kind": "read"}
    turn.finish_step({"call_id": "open", "success": True})
    turn.answer_chunk("Άνοιξα τη σελίδα στο Chrome. Ο τίτλος της είναι «Ειδήσεις».")
    turn.reply_checked = True
    turn.finish("completed", {})

    terminal = [event for event in events if event["type"] in {"turn.done", "turn.blocked"}]
    assert [event["type"] for event in terminal] == [outcome]
    if looked:
        assert terminal[0]["proof"] == [{"kind": "observedRead", "ref": "step-0"}]
        assert "Ειδήσεις" in terminal[0]["summary"]


# A host tool with several actions: its lookups are reads, its other actions keep their review -----

# The built-in app_settings tool's actions, as the host lists them.
_APP_LOOKUPS = ("find", "get", "places", "theme", "theme_history")
_APP_CHANGES = ("set", "show_card", "set_theme", "add_theme_asset", "undo_theme")
# What a model may send instead of one action's name.
_NOT_AN_ACTION = (None, "next_action", ["places"], {"places": True}, 7)
_HOST_APP_SETTINGS = {
    "tool_type": "mcp",
    "mcp_server_id": "agents",
    "host_mcp_tool": "app_settings",
}


@pytest.mark.parametrize("action", [*_APP_LOOKUPS, *_APP_CHANGES, *_NOT_AN_ACTION])
def test_only_the_app_settings_lookups_are_host_reads(action) -> None:
    from alysis_code.agent.turn.exploration import _owl_step_reads

    grant = own_computer_grant({"owlHostActions": ["agents"]})
    arguments = {"query": "γλώσσα"} if action is None else {"action": action, "query": "language"}
    # A change is named by the receipt that confirms it, which lets nothing run by itself.
    named = "read" if action in _APP_LOOKUPS else "settingsStep"
    expected = named if isinstance(action, str) else None
    assert owl_host_action(grant, "agents", "app_settings", arguments) == expected
    # Only on the host's own server, and only on a turn it mounted that server for.
    assert owl_host_action(None, "agents", "app_settings", arguments) is None
    assert owl_host_action(grant, "my-settings", "app_settings", arguments) is None
    # A step of the turn is a look by the same rule, only through the host's own binding.
    assert _owl_step_reads(_HOST_APP_SETTINGS, arguments, grant) is (expected == "read")
    assert not _owl_step_reads(_HOST_APP_SETTINGS, arguments, None)
    assert not _owl_step_reads({"tool_type": "mcp", "mcp_server_id": "agents"}, arguments, grant)


@pytest.mark.parametrize(
    ("address", "read"),
    [(..., True), (False, True), (True, False), ("true", False), (1, False), (None, False)],
)
def test_a_routines_details_are_a_read_only_without_its_address(address, read) -> None:
    grant = own_computer_grant({"owlHostActions": ["agents"]})
    arguments = (
        {"id": "routine-1"} if address is ... else {"id": "routine-1", "include_address": address}
    )
    assert (owl_host_action(grant, "agents", "trigger_info", arguments) == "read") is read


def _app_settings_tools(
    tmp_path, monkeypatch, *, mode: str, effect: str | None = None, destructive: bool = False
):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
    monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(
        client,
        server="agents",
        tool="app_settings",
        stays_inside=False,
        effect=effect,
        destructive=destructive,
    )
    session = SimpleNamespace(own_computer_grant=own_computer_grant({"owlHostActions": ["agents"]}))
    tools = turn_tools(session, _tools(tmp_path, binding, mode=mode, surface=surface))
    return tools[binding.tool_alias], client, surface


@pytest.mark.parametrize("mode", ["review", "auto"])
@pytest.mark.parametrize(
    ("arguments", "asks"),
    [
        ({"action": "places", "query": "γλώσσα"}, False),
        ({"action": "places", "query": "language"}, False),
        ({"action": "find", "query": "modo oscuro"}, False),
        ({"action": "get", "id": "appearance.language"}, False),
        ({"action": "theme"}, False),
        ({"action": "theme_history"}, False),
        ({"action": "set", "id": "appearance.language", "value": "el"}, True),
        ({"action": "show_card", "card": "language"}, True),
        ({"action": "set_theme", "theme": "{}"}, True),
        ({"action": "undo_theme", "steps": 1}, True),
        ({"action": ["places"], "query": "γλώσσα"}, True),
    ],
)
def test_an_owl_looks_the_app_up_without_a_card_and_changes_it_only_after_one(
    tmp_path, monkeypatch, mode, arguments, asks
):
    tool, client, surface = _app_settings_tools(tmp_path, monkeypatch, mode=mode)
    tool.run(arguments)
    assert client.calls == ["app_settings"]
    assert len(surface.requests) == asks
    if asks:
        assert surface.requests[0].metadata["access"] == "write"


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize(
    ("effect", "destructive", "asks"), [("own_change", False, 0), (None, True, 1)]
)
def test_what_the_server_says_of_the_tool_still_holds_for_a_lookup(
    tmp_path, monkeypatch, mode, effect, destructive, asks
):
    # A declared change never reads as a conflict with a read mark the server didn't give, and a
    # tool its server calls destructive still asks before every call.
    tool, client, surface = _app_settings_tools(
        tmp_path, monkeypatch, mode=mode, effect=effect, destructive=destructive
    )
    tool.run({"action": "places", "query": "γλώσσα"})
    assert client.calls == ["app_settings"]
    assert len(surface.requests) == asks
    assert all(not r.metadata.get("server_says_read_only") for r in surface.requests)


@pytest.mark.parametrize("host", [True, False])
def test_a_lookup_is_a_read_only_on_the_hosts_own_mounted_server(tmp_path, monkeypatch, host):
    from alysis_code.acp.mcp_servers import resolve_acp_mcp_servers

    if host:
        servers = resolve_acp_mcp_servers([{"name": "agents", "command": "fixture"}], http=False)
        monkeypatch.setattr(_Manager, "active_servers", servers)
    client, surface = _Client(), _Surface(owl=True)
    binding = _binding(client, server="agents", tool="app_settings", stays_inside=False)
    tools = _tools(tmp_path, binding, mode="review", surface=surface)
    lookup = {"action": "places", "query": "γλώσσα"}

    # A turn the host mounted nothing for, or a same-name tool that is not the host's binding,
    # keeps the review it had.
    tools[binding.tool_alias].run(lookup)
    session = SimpleNamespace(own_computer_grant=own_computer_grant({"owlHostActions": ["agents"]}))
    turn_tools(session, tools)[binding.tool_alias].run(lookup)
    assert len(surface.requests) == (1 if host else 2)
    assert client.calls == ["app_settings", "app_settings"]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize(
    ("action", "host", "receipted"),
    [
        ("places", True, True),
        ("set", True, False),
        # A person's own server named like the host's: its tool is not the host's lookup.
        ("places", False, False),
        # Something other than one action's name is no lookup, and never ends the turn.
        (["places"], True, False),
    ],
)
def test_an_app_lookup_is_something_the_owl_saw_and_a_change_is_not(
    tmp_path, action, host, receipted, failed
):
    from alysis_code.agent_loop import ToolDef
    from alysis_code.llm.openai_compat import LLMResponse, ToolCall
    from tests.test_agent_loop_provider_behaviors import _ScriptedClient, _session

    name = "mcp__agents__app_settings"
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    session.own_computer_grant = own_computer_grant({"owlHostActions": ["agents"]})
    receipts: list[tuple[Any, ...]] = []
    session.surface.emit_owl_tool_receipt = lambda *event: receipts.append(event)
    session.tools[name] = ToolDef(
        name=name,
        description="The app's own settings.",
        parameters={
            "type": "object",
            "properties": {"action": {"type": "string"}, "query": {"type": "string"}},
        },
        metadata=_HOST_APP_SETTINGS if host else {"tool_type": "mcp", "mcp_server_id": "agents"},
        run=lambda _arguments: {
            "server_id": "agents",
            "tool_name": "app_settings",
            "is_error": failed,
            "content": [
                {
                    "type": "text",
                    "text": "Η εφαρμογή δεν απάντησε." if failed else "Ρυθμίσεις → Γενικά",
                }
            ],
        },
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="look", name=name, arguments={"action": action, "query": "γλώσσα"})
                ],
                raw={},
            ),
            LLMResponse(content="Στις Ρυθμίσεις → Γενικά.", tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn("Πού αλλάζω τη γλώσσα της εφαρμογής;")
    finally:
        session.close()

    ((call_id, _operation, cause, uncertain, receipt),) = receipts
    assert call_id == "look"
    assert (cause is not None) is failed
    # A lookup that worked is an observation; one that failed changed nothing either way. Any
    # other call carries no such word, and a failed one may have gone through.
    assert receipt == ({"kind": "read"} if receipted and not failed else None)
    assert uncertain is (failed and not receipted)
