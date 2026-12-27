"""A place the request names on the owl's own computer is not one on the host the Engine runs on:
the host neither asks to look at it nor counts it as missing."""

from __future__ import annotations

from typing import Any

import pytest

from alysis_code.agent.acceptance_contract import (
    AcceptanceCriterionEnforcement,
    AcceptanceCriterionKind,
    AcceptancePathRole,
    DeclaredRequirements,
    _resolve_acceptance_path,
    build_acceptance_contract,
)
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.person_request import OwnComputerGrant, every_turn_grant
from alysis_code.surface import ApprovalDecision
from alysis_code.surface.noop_surface import NoopSurface
from tests.test_agent_loop_provider_behaviors import _event_payloads, _ScriptedClient, _session
from tests.test_owl_steps_not_performed import NAME, OWN_COMPUTER, _with_tool

COMPUTER = every_turn_grant({"computer": True})
ITS_COMMANDS = every_turn_grant({"agents": ["read_file", "vm_exec"]})
ONLY_READS = every_turn_grant({"agents": ["read_file"]}, ["agents"])


class _Asked(NoopSurface):
    def __init__(self) -> None:
        self.kinds: list[str] = []

    def request_approval(self, request: Any) -> ApprovalDecision:
        self.kinds.append(request.kind)
        return ApprovalDecision(allow=False)


def _write_a_file(tmp_path, grant, *, mode: str, name: str, folder: str, answer: str):
    surface = _Asked()
    session = _session(
        tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode=mode, surface=surface
    )
    session.owl_turn_updates = True
    session.own_computer_grant = grant
    ran: list[dict[str, Any]] = []

    def run(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(arguments)
        return {"server_id": "computer", "tool_name": "x", "is_error": False, "content": []}

    _with_tool(session, run, OWN_COMPUTER)
    declared = {"paths": [{"name": name, "directory": folder, "role": "required_output"}]}
    session.client = _ScriptedClient(
        [
            LLMResponse(content="", tool_calls=[ToolCall(id=i, name=n, arguments=a)], raw={})
            for i, n, a in (("a", "task_artifacts", declared), ("b", NAME, {"text": "x"}))
        ]
        + [LLMResponse(content=answer, tool_calls=[], raw={})] * 3
    )
    try:
        session.run_turn(f"{folder}/{name}")
    finally:
        session.close()
    finals = _event_payloads(session.store.path, "final")
    return surface.kinds, ran, finals[-1]["content"] if finals else None


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
@pytest.mark.parametrize(
    ("grant", "folder", "name", "answer"),
    [
        (COMPUTER, "/workspace", "δεύτερο.txt", "Το έγραψα."),
        (ITS_COMMANDS, "/home/owl/報告", "第二.md", "写好了。"),
        (COMPUTER, "notes", "second.txt", "It is written."),
    ],
)
def test_a_file_the_owl_makes_on_its_own_computer_is_neither_asked_about_nor_called_missing(
    tmp_path, grant, mode, folder, name, answer
):
    asked, ran, final = _write_a_file(
        tmp_path, grant, mode=mode, name=name, folder=folder, answer=answer
    )

    assert asked == []
    assert len(ran) == 1
    assert final == answer


@pytest.mark.parametrize("grant", [None, ONLY_READS])
def test_without_a_computer_of_its_own_the_host_still_asks_to_look(tmp_path, grant):
    asked, _ran, _final = _write_a_file(
        tmp_path, grant, mode="auto", name="second.txt", folder="/elsewhere", answer="Done."
    )

    assert asked == ["fs_read"]


@pytest.mark.parametrize(
    ("grant", "has_one"),
    [
        (COMPUTER, True),
        (ITS_COMMANDS, True),
        (ONLY_READS, False),
        (OwnComputerGrant(), False),
    ],
)
def test_a_grant_says_whether_the_owl_has_a_computer(grant, has_one):
    assert grant.has_computer() is has_one


@pytest.mark.parametrize(
    ("grant", "server", "tool", "arguments", "is_one"),
    [
        (ITS_COMMANDS, "agents", "vm_exec", {"command": "ls"}, True),
        (ITS_COMMANDS, "agents", "use_tool", {"name": "vm_exec", "arguments": {}}, True),
        (ITS_COMMANDS, "agents", "use_tool", {"name": "send_message", "arguments": {}}, False),
        (ITS_COMMANDS, "agents-2", "vm_exec", {"command": "ls"}, False),
        (OwnComputerGrant(), "agents", "vm_exec", {"command": "ls"}, False),
    ],
)
def test_only_the_hosts_own_command_tool_runs_commands_there(
    grant, server, tool, arguments, is_one
):
    assert (
        grant.computer_command(server, tool, arguments, stays_inside=False, tells_outcome=False)
        is is_one
    )


def test_what_must_stay_as_it_is_on_the_host_is_still_required(tmp_path):
    (tmp_path / "παλιό.txt").write_text("α", encoding="utf-8")
    inside = str(tmp_path / "νέο.txt")

    def contract(elsewhere: bool):
        refs = [
            _resolve_acceptance_path(root=tmp_path, raw_text=text, role=role, clause=text)
            for text, role in (
                ("παλιό.txt", AcceptancePathRole.PRESERVATION_TARGET),
                ("άλλο.txt", AcceptancePathRole.REQUIRED_OUTPUT),
                (inside, AcceptancePathRole.REQUIRED_OUTPUT),
            )
        ]
        return build_acceptance_contract(
            root=tmp_path,
            instruction=f"παλιό.txt άλλο.txt {inside}",
            interpreted_path_refs=refs,
            declared=DeclaredRequirements(commands=("node --test",)),
            elsewhere=elsewhere,
        )

    def required(elsewhere: bool) -> list[tuple[AcceptanceCriterionKind, tuple[str, ...]]]:
        return [
            (item.kind, item.paths)
            for item in contract(elsewhere).criteria
            if item.enforcement == AcceptanceCriterionEnforcement.HARD
        ]

    kinds = AcceptanceCriterionKind
    kept = (kinds.PRESERVATION_UNCHANGED_PATH, ("παλιό.txt",))
    made = (kinds.REQUIRED_ARTIFACT_PATH, ("νέο.txt",))
    assert required(True) == [kept, made]
    assert required(False) == [
        kept,
        (kinds.REQUIRED_ARTIFACT_PATH, ("άλλο.txt",)),
        made,
        (kinds.EXPLICIT_COMMAND_IO, ()),
    ]
