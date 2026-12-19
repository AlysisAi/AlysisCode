"""In Full access the CLI answers every approval itself, as the desktop app does.

The engine still raises a request there for some actions: a command whose effects it can't
work out, a change on a remote service, a credential. The app says yes to those when its
chat has Full access, so a person who picked the same mode in the CLI must not get a card.
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from alysis_code.agent.action_approval import decide_action_approval
from alysis_code.agent.errors import AgentRuntimeError
from alysis_code.agent.session import _build_workspace_trust_prompt
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.cli_impl.tui.surface import TuiSurface
from alysis_code.cli_impl.tui.transcript import TuiTranscript
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, ApprovalRequest, NoopSurface, StandingApproval
from alysis_code.surface.hidden_surface import NestedSubagentSurface
from alysis_code.surface.rich_surface import RichSurface

ALWAYS_ASK = {"mandatory_explicit_approval": True, "always_ask_person": True}
REQUESTS = {
    "a command": ApprovalRequest("shell_run", "r", "touch αρχείο.txt", metadata=ALWAYS_ASK),
    "a connected app": ApprovalRequest(
        "mcp", "r", "create a page", metadata={**ALWAYS_ASK, "access": "write"}
    ),
    "a credential": ApprovalRequest(
        "sandbox_access", "r", "read a token", metadata={**ALWAYS_ASK, "access": "control"}
    ),
}


class _Runner:
    def __init__(self) -> None:
        self.ran: list[str] = []

    def run(self, *, root: Path, cwd: Path, cmd: str, timeout_s: int, **_: object):
        self.ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def _full_screen(cards: list[ApprovalRequest]) -> TuiSurface:
    def refuse(request: ApprovalRequest) -> ApprovalDecision:
        cards.append(request)
        return ApprovalDecision(allow=False)

    return TuiSurface(TuiTranscript(), request_approval_ui=refuse)


def _classic(cards: list[ApprovalRequest]) -> RichSurface:
    surface = RichSurface(console=Console(file=io.StringIO()))

    def refuse(request: ApprovalRequest) -> ApprovalDecision:
        cards.append(request)
        return ApprovalDecision(allow=False)

    surface.request_approval = refuse  # type: ignore[method-assign]
    return surface


def _subagent(cards: list[ApprovalRequest]) -> NestedSubagentSurface:
    return NestedSubagentSurface(
        _full_screen(cards), subagent_name="helper", subagent_mode="fullaccess"
    )


CLI_SURFACES = pytest.mark.parametrize("make", [_full_screen, _classic, _subagent])

COMMANDS = pytest.mark.parametrize(
    "command",
    [
        "ls -l",
        "touch notes.txt",
        "python3 -c 'print(1)'",
        "git push origin main",
        "unknown-tool --go",
    ],
)


def _decide(surface: object, request: ApprovalRequest, mode: str, root: Path, attended=True):
    return decide_action_approval(
        request, mode=mode, root=root, surface=surface, can_ask_person=attended
    )


def _shell(root: Path, surface: object, runner: _Runner, *, mode: str, unattended: bool = False):
    return build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        store=SessionStore(
            enabled=False,
            sessions_dir=root / "sessions",
            session_id="test",
            cwd=str(root),
            repo_root=str(root),
        ),
        mode=mode,
        yes=False,
        non_interactive=unattended,
        surface=surface,
        shell_runner=runner,
    )["shell_run"]


@CLI_SURFACES
@pytest.mark.parametrize("what", REQUESTS)
def test_full_access_never_opens_a_card(tmp_path: Path, make, what: str) -> None:
    cards: list[ApprovalRequest] = []
    assert _decide(make(cards), REQUESTS[what], "fullaccess", tmp_path).allow
    assert cards == []


@CLI_SURFACES
@pytest.mark.parametrize("mode", ["review", "auto"])
@pytest.mark.parametrize("what", REQUESTS)
def test_every_other_mode_still_asks(tmp_path: Path, make, mode: str, what: str) -> None:
    cards: list[ApprovalRequest] = []
    assert not _decide(make(cards), REQUESTS[what], mode, tmp_path).allow
    assert cards == [REQUESTS[what]]


@COMMANDS
@CLI_SURFACES
def test_commands_run_without_a_card(tmp_path: Path, make, command: str) -> None:
    cards: list[ApprovalRequest] = []
    runner = _Runner()
    _shell(tmp_path, make(cards), runner, mode="fullaccess").run({"cmd": command})
    assert runner.ran == [command]
    assert cards == []


@pytest.mark.parametrize("attended", [True, False])
def test_a_deny_rule_still_stops_the_action(tmp_path: Path, attended: bool) -> None:
    surface = _full_screen([])
    surface.standing_approval = lambda _: StandingApproval("deny", "saved rule")
    decision = _decide(surface, REQUESTS["a command"], "fullaccess", tmp_path, attended)
    assert not decision.allow and decision.status == "denied_by_policy"


@pytest.mark.parametrize("unattended", [False, True])
def test_the_command_denylist_still_stops_the_command(tmp_path: Path, unattended: bool) -> None:
    runner = _Runner()
    shell = _shell(tmp_path, _classic([]), runner, mode="fullaccess", unattended=unattended)
    with pytest.raises(AgentRuntimeError, match="denylist"):
        shell.run({"cmd": "rm -rf /"})
    assert runner.ran == []


@pytest.mark.parametrize("what", REQUESTS)
def test_a_host_that_does_not_answer_for_the_person_is_still_asked(
    tmp_path: Path, what: str
) -> None:
    class Host(NoopSurface):
        asked = 0

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.asked += 1
            return ApprovalDecision(allow=False)

    host = Host()
    assert not _decide(host, REQUESTS[what], "fullaccess", tmp_path).allow
    assert host.asked == 1
    nested = NestedSubagentSurface(host, subagent_name="helper", subagent_mode="fullaccess")
    assert not _decide(nested, REQUESTS[what], "fullaccess", tmp_path).allow
    assert host.asked == 2


@CLI_SURFACES
@COMMANDS
def test_a_scripted_run_needs_nobody_there(tmp_path: Path, make, command: str) -> None:
    cards: list[ApprovalRequest] = []
    runner = _Runner()
    _shell(tmp_path, make(cards), runner, mode="fullaccess", unattended=True).run({"cmd": command})
    assert runner.ran == [command]
    assert cards == []


@pytest.mark.parametrize("mode", ["review", "auto"])
def test_a_scripted_run_in_any_other_mode_still_refuses(tmp_path: Path, mode: str) -> None:
    runner = _Runner()
    shell = _shell(tmp_path, _classic([]), runner, mode=mode, unattended=True)
    with pytest.raises(AgentRuntimeError, match="Nobody can be asked"):
        shell.run({"cmd": "git push origin main"})
    assert runner.ran == []


@pytest.mark.parametrize("what", REQUESTS)
def test_a_host_with_nobody_there_still_refuses(tmp_path: Path, what: str) -> None:
    with pytest.raises(AgentRuntimeError, match="Nobody can be asked"):
        _decide(NoopSurface(), REQUESTS[what], "fullaccess", tmp_path, attended=False)


def test_trusting_a_workspace_is_still_the_persons_call(tmp_path: Path) -> None:
    cards: list[ApprovalRequest] = []
    ask = _build_workspace_trust_prompt(surface=_full_screen(cards), non_interactive=False)
    assert ask is not None
    request = SimpleNamespace(
        repo_root=str(tmp_path),
        overrides_sha256="0",
        plugins_added=[],
        plugins_removed=[],
        model_dump=lambda **_: {},
    )
    assert ask(request) is False  # type: ignore[arg-type]
    assert [card.kind for card in cards] == ["workspace_trust"]
