"""A check that the sandbox kept from a local port says so, instead of blaming the project."""

from __future__ import annotations

import io
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest
from rich.console import Console
from test_approval_review import _reviewer, _Surface

from alysis_code import verify_gate
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect
from alysis_code.closed_local_ports import (
    closes_local_ports,
    names_a_refused_local_port,
    times_out_where_a_program_listens,
)
from alysis_code.config import AppConfig
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings


@pytest.mark.parametrize(
    "said",
    [
        "Error: listen EPERM: operation not permitted 127.0.0.1",
        "Error: listen EPERM: operation not permitted 0.0.0.0:3000",
        "Error: connect EPERM 127.0.0.1:5432 - Local (0.0.0.0:0)",
        "panic: listen tcp 127.0.0.1:0: bind: operation not permitted",
        "listen tcp :8080: bind: operation not permitted",
        "dial tcp [::1]:8080: connect: operation not permitted",
        "Operation not permitted - bind(2) for 127.0.0.1:3000 (Errno::EPERM)",
        "Failed to listen on localhost:8000 (reason: Operation not permitted)",
        "[Errno 1] error while attempting to bind on address ('127.0.0.1', 80): "
        "operation not permitted",
        '  File "/usr/lib/python3/socketserver.py", line 478, in server_bind\n'
        "    self.socket.bind(self.server_address)\n"
        "PermissionError: [Errno 1] Operation not permitted",
    ],
)
def test_programs_name_the_port_that_macos_refused(said: str) -> None:
    output = f"λάθος στον έλεγχο\n{said}\n1 failed"
    assert names_a_refused_local_port(output, "seatbelt")
    assert not names_a_refused_local_port(output, "bwrap")
    assert not names_a_refused_local_port(output, None)


@pytest.mark.parametrize(
    "said",
    [
        "Error: connect EACCES 127.0.0.1:5432 - Local (0.0.0.0:0)",
        "Error: connect EACCES ::1:5432 - Local (:::0)",
        # Windows writes its own words in the person's language, the number stays.
        "Failed to establish a new connection to 127.0.0.1: [WinError 10013] Απαγορεύεται η "
        "πρόσβαση",
    ],
)
def test_programs_name_the_port_that_windows_refused(said: str) -> None:
    assert names_a_refused_local_port(f"λάθος\n{said}\n1 failed", "windows-mxc")


@pytest.mark.parametrize(
    ("said", "backend"),
    [
        # A low port needs more rights, in a sandbox or not.
        ("Error: listen EACCES: permission denied 127.0.0.1:80", "seatbelt"),
        ("listen tcp 127.0.0.1:443: bind: permission denied", "seatbelt"),
        (
            "    s.bind(('127.0.0.1', 80))\nPermissionError: [Errno 13] Permission denied",
            "seatbelt",
        ),
        # The Windows sandbox lets a program listen: somebody else holds this port.
        ("Error: listen EACCES: permission denied 0.0.0.0:80", "windows-mxc"),
        ("    s.bind(('127.0.0.1', 80))\nPermissionError: [WinError 10013] Zugriff", "windows-mxc"),
    ],
)
def test_a_port_refused_for_another_reason_is_not_the_sandbox(said: str, backend: str) -> None:
    assert not names_a_refused_local_port(said, backend)


@pytest.mark.parametrize(
    "said",
    [
        "Error: listen EADDRINUSE: address already in use 127.0.0.1:3000",
        "Error: connect ECONNREFUSED 127.0.0.1:80",
        "Error: connect EACCES /var/run/docker.sock",
        "Error: connect EPERM 93.184.216.34:443 - Local (0.0.0.0:0)",
        "Error: connect EPERM 2606:2800:220::1946:443 - Local (:::0)",
        "PermissionError: [Errno 13] Permission denied: 'τιμές.txt'",
        "Error: EACCES: permission denied, open '/etc/hosts'",
        "AssertionError: expected 'listen on 127.0.0.1', got 10013",
        "",
    ],
)
def test_other_failures_are_the_projects_own(said: str) -> None:
    for backend in ("seatbelt", "windows-mxc"):
        assert not names_a_refused_local_port(said, backend)


def test_only_a_sandbox_without_local_ports_closes_them() -> None:
    closed, opened = ShellSandboxSettings(), ShellSandboxSettings(preview_access="local")
    for backend in ("seatbelt", "windows-mxc"):
        assert closes_local_ports(closed, backend) and not closes_local_ports(opened, backend)
    # On Linux a command has local ports of its own, and outside a sandbox the computer's.
    for backend in ("bwrap", "host", None):
        assert not closes_local_ports(closed, backend)


@pytest.fixture
def server():
    """A server that runs outside the sandbox, by its port."""
    with socket.create_server(("127.0.0.1", 0)) as listening:
        yield listening.getsockname()[1]


_TIMEOUTS = [
    "Error: connect ETIMEDOUT 127.0.0.1:{port}",
    "errno: -4039, code: 'ETIMEDOUT', syscall: 'connect', address: '127.0.0.1', port: {port}",
    "HTTPConnectionPool(host='127.0.0.1', port={port}): [WinError 10060] Η σύνδεση απέτυχε",
    "tcp connect to localhost:{port} failed: Zeitüberschreitung (os error 10060)",
]


@pytest.mark.parametrize("said", _TIMEOUTS)
def test_a_timeout_counts_only_where_a_server_takes_connections(said: str, server: int) -> None:
    output = f"λάθος\n{said.format(port=server)}\n1 failed"
    assert times_out_where_a_program_listens(output, "windows-mxc")
    # The other sandboxes don't answer that way: there it is the project's own.
    for backend in ("seatbelt", "bwrap", None):
        assert not times_out_where_a_program_listens(output, backend)


@pytest.mark.parametrize("said", _TIMEOUTS)
def test_a_missing_server_is_never_excused(said: str) -> None:
    with socket.create_server(("127.0.0.1", 0)) as ended:
        port = ended.getsockname()[1]
    assert not times_out_where_a_program_listens(said.format(port=port), "windows-mxc")


@pytest.mark.parametrize(
    "said",
    [
        # Connected, but the answer never came: the server hangs.
        "TimeoutError: no answer from http://127.0.0.1:{port} after 5000 ms",
        "Error: connect ECONNREFUSED 127.0.0.1:{port}",
        "Error: connect ETIMEDOUT 93.184.216.34:{port} - Local (127.0.0.1:{port})",
        "Error: connect ETIMEDOUT 127.0.0.1:99999",
        "Error: connect ETIMEDOUT 127.0.0.1",
    ],
)
def test_other_failures_beside_a_running_server_are_its_own(said: str, server: int) -> None:
    assert not times_out_where_a_program_listens(said.format(port=server), "windows-mxc")


class _Closed(HostShellRunner):
    """The sandbox as it is for a check: the program is refused its port."""

    said = "Error: listen EPERM: operation not permitted 127.0.0.1\n1 failed\n"

    def run(self, **kwargs):
        return subprocess.CompletedProcess([], 1, self.said, "")


class _Opened(HostShellRunner):
    def run(self, **kwargs):
        return subprocess.CompletedProcess([], 0, "# tests 1\n# pass 1\n# fail 0\n", "")


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "private-config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "private-data"))
    chat = tmp_path / "Διακομιστής"
    chat.mkdir()
    (chat / "server.test.js").write_text("// opens a port\n", encoding="utf-8")
    seatbelt = lambda *_a, **_k: SimpleNamespace(backend="seatbelt")  # noqa: E731
    monkeypatch.setattr("alysis_code.sandbox_runner.select_shell_sandbox_backend", seatbelt)
    monkeypatch.setattr(verify_gate, "select_shell_sandbox_backend", seatbelt)
    monkeypatch.setattr(verify_gate, "build_shell_runner_from_settings", lambda *a, **k: _Closed())
    asked = []

    def granted(settings, *args, **kwargs):
        asked.append(settings)
        return _Opened() if settings.preview_access == "local" else _Closed()

    monkeypatch.setattr("alysis_code.sandbox_runner.build_shell_runner_from_settings", granted)
    monkeypatch.setattr(sys, "platform", "darwin")
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for it."}
    reviewer, _, store = _reviewer(chat, [allow] * 4, user_message="Έλεγξε τον διακομιστή")
    built = build_tools(
        root=chat,
        console=Console(file=io.StringIO()),
        surface=_Surface(allow=True),
        store=store,
        mode="auto",
        yes=False,
        cfg=AppConfig(model="unused"),
        shell_runner=_Closed(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=True,
    )
    return SimpleNamespace(chat=chat, asked=asked, **{"all": built})


def test_a_refused_port_is_told_apart_and_never_counts_as_passed(tools) -> None:
    result = tools.all["verify_run"].run({"commands": ["node --test"]})
    assert result["command_results"][0]["local_port_refused"] is True
    assert "says nothing about the project" in result["local_port_note"]
    assert "permissions.local_preview=true" in result["local_port_note"]
    assert result["all_passed"] is False and result["status"] == "failed"
    # Nothing was opened for it: the check itself asks for no access.
    assert not tools.asked


def test_a_check_of_a_running_server_on_windows_says_that_the_sandbox_can_be_why(
    tools, server, monkeypatch
) -> None:
    windows = lambda *_a, **_k: SimpleNamespace(backend="windows-mxc")  # noqa: E731
    monkeypatch.setattr(verify_gate, "select_shell_sandbox_backend", windows)
    monkeypatch.setattr(_Closed, "said", f"Error: connect ETIMEDOUT 127.0.0.1:{server}\n1 failed\n")
    result = tools.all["verify_run"].run({"commands": ["node --test"]})
    assert result["command_results"][0]["local_port_refused"] is True
    assert "can be why" in result["local_port_note"]
    assert result["all_passed"] is False and result["status"] == "failed"
    assert not tools.asked


def test_a_real_failure_beside_the_refused_port_still_counts(tools, monkeypatch) -> None:
    both = f"{_Closed.said}AssertionError: 10 !== 12\n2 failed\n"
    monkeypatch.setattr(_Closed, "said", both)
    result = tools.all["verify_run"].run({"commands": ["npm test"]})
    [row] = result["command_results"]
    assert (row["status"], result["status"], result["all_passed"]) == ("failed", "failed", False)
    assert "any other failure counts" in result["local_port_note"]


def test_a_failure_of_the_project_stays_one(tools, monkeypatch) -> None:
    monkeypatch.setattr(_Closed, "said", "AssertionError: 10 !== 12\n1 failed\n")
    result = tools.all["verify_run"].run({"commands": ["node --test"]})
    assert "local_port_note" not in result
    assert "local_port_refused" not in result["command_results"][0]


@pytest.fixture
def settles(tools, monkeypatch):
    """Whether a run with the port settles a refused check. In the real sandbox they are two scopes."""
    monkeypatch.setattr(verify_gate, "execution_scope_fingerprint", lambda runner: "a" * 64)
    monkeypatch.setattr(
        "alysis_code.tools.shell.execution_scope_fingerprint", lambda runner: "b" * 64
    )

    def run(check: str, again: str) -> bool:
        state = TurnExecutionState(execution_requested=True)

        def call(tool, args):
            result = tools.all[tool].run(args)
            _record_tool_effect(
                root=tools.chat,
                state=state,
                tool_name=tool,
                arguments=args,
                status="ok",
                result=result,
                known_verification_commands=[],
                scope_environment_known=False,
            )
            return result

        call("verify_run", {"commands": [check]})
        assert state.last_verification_passed is False
        assert len(state.observed_verification_failures) == 1
        opened = {"cmd": again, "permissions": {"local_preview": True, "reason": "Τοπική θύρα"}}
        assert call("shell_run", opened)["exit_code"] == 0
        assert [settings.preview_access for settings in tools.asked] == ["local"]
        settled = not state.observed_verification_failures
        assert state.last_verification_passed is settled
        return settled

    return run


@pytest.mark.parametrize("tests", ["node --test", "npm test", "pytest -q tests"])
@pytest.mark.parametrize("refused", [True, False])
def test_the_same_tests_with_the_port_settle_it(settles, monkeypatch, tests, refused) -> None:
    if not refused:
        monkeypatch.setattr(_Closed, "said", "AssertionError: 10 !== 12\n1 failed\n")
    # A failure of the project's own is not settled by a run elsewhere.
    assert settles(tests, tests) is refused


@pytest.mark.parametrize("tests", ["node --test", "npm test", "pytest -q tests"])
@pytest.mark.parametrize("before", ["SKIP_SUMS=1 ", "env SKIP_SUMS=1 "])
def test_a_run_that_can_leave_a_test_out_settles_nothing(
    settles, monkeypatch, tests, before
) -> None:
    both = f"{_Closed.said}AssertionError: 10 !== 12\n2 failed\n"
    monkeypatch.setattr(_Closed, "said", both)
    assert not settles(tests, before + tests)
