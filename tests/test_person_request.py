"""The person's own request is the permission for what stays inside the owl's own computer.

The host vouches per prompt that the person started the turn and names that computer's tools
(``_meta.alysis.personRequest``); those calls run without a review or a card, in every mode.
Everything else keeps the approval mode: input to websites, other servers, tools that ask every
time, and every turn the person didn't start.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent_loop import build_tools
from alysis_code.bots.browser_tools import DEFINITIONS as BROWSER_DEFINITIONS
from alysis_code.bots.browser_tools import NO_WEBSITE_APPROVAL_TOOLS
from alysis_code.bots.desktop import DEFINITIONS as DESKTOP_DEFINITIONS
from alysis_code.config import AppConfig
from alysis_code.mcp.config import host_server_id
from alysis_code.mcp.manager import McpToolBinding
from alysis_code.owl_computer.host import OWN_COMPUTER_META, stays_inside
from alysis_code.owl_computer.mcp_server import mcp_tool
from alysis_code.person_request import (
    OwnComputerGrant,
    PersonRequestError,
    grant_scope,
    own_computer_grant,
    permitted_by_request,
    tool_stays_in_own_computer,
    turn_tools,
)
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, ApprovalRequest, NoopSurface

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
    def __init__(self, *bindings: McpToolBinding) -> None:
        self.tool_bindings = tuple(bindings)


class _Surface(NoopSurface):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[ApprovalRequest] = []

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
    ],
)
def test_anything_malformed_is_refused_never_half_read(value: Any) -> None:
    with pytest.raises(PersonRequestError):
        own_computer_grant(value)


def test_a_queued_grant_reads_back_the_same_and_a_tampered_one_is_refused() -> None:
    assert OwnComputerGrant.from_payload(GRANT.to_payload()) == GRANT
    assert OwnComputerGrant.from_payload(None) is None
    for bad in ("computer", {"declared_servers": "computer", "tools": []}, {"tools": [["a"]]}):
        with pytest.raises(PersonRequestError):
            OwnComputerGrant.from_payload(bad)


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


def test_the_owls_computer_says_which_tools_stay_inside_it() -> None:
    for name in ("computer_run", "computer_save_file", "computer_observe", "computer_launch"):
        assert name in DESKTOP_DEFINITIONS and stays_inside(name), name
    # Pointer and keyboard input lands in whichever window has it, the browser's included, so it
    # can reach a website: its card stays.
    for name in (
        "computer_click",
        "computer_type",
        "computer_key",
        "computer_scroll",
        "computer_pointer",
        "computer_element",
    ):
        assert name in DESKTOP_DEFINITIONS and not stays_inside(name), name
    acting = [name for name in BROWSER_DEFINITIONS if name not in NO_WEBSITE_APPROVAL_TOOLS]
    assert {"browser_type", "browser_click", "browser_fill", "browser_upload"} <= set(acting)
    for name in acting:
        # Input to a website reaches past the computer: its card stays.
        assert not stays_inside(name), name
    for name in NO_WEBSITE_APPROVAL_TOOLS:
        assert stays_inside(name), name
    # A tool the list doesn't know never says so.
    assert not stays_inside("browser_something_new")
    assert not stays_inside("something_new")


def test_the_mcp_server_passes_on_what_the_host_says_and_adds_nothing() -> None:
    def listed(name: str, **extra: Any) -> dict[str, Any]:
        schema = {"function": {"name": name, "description": "", "parameters": {"type": "object"}}}
        return mcp_tool({**schema, **extra})

    assert tool_stays_in_own_computer(listed("computer_run", _meta=OWN_COMPUTER_META))
    assert not tool_stays_in_own_computer(listed("computer_run"))
    assert "_meta" not in listed("browser_type")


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


def test_a_tool_that_asks_every_time_still_asks(tmp_path: Path) -> None:
    client, surface = _Client(), _Surface()
    tools = _tools(tmp_path, _binding(client, effect="asks"), mode="fullaccess", surface=surface)
    with grant_scope(GRANT):
        tools["mcp__computer__computer_run"].run({})
    [request] = surface.requests
    assert request.metadata["always_ask_person"] is True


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
