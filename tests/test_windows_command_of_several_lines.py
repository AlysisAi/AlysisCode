"""cmd.exe runs only the first line of a command, so one of several lines isn't started there."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from alysis_code import sandbox_runner
from alysis_code.background_runner import HostBackgroundRunner
from alysis_code.config import ConfigError
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.tools.errors import ShellError
from alysis_code.tools.shell import shell_run

SEVERAL_LINES = "echo one\necho two"


@pytest.fixture
def on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_runner.platform, "system", lambda: "Windows")
    monkeypatch.setenv("COMSPEC", r"C:\Windows\System32\cmd.exe")


@pytest.mark.usefixtures("on_windows")
@pytest.mark.parametrize("command", [SEVERAL_LINES, "echo one\r\necho two\r\n", 'x -c "a\nb\n"'])
def test_a_command_of_several_lines_says_that_nothing_ran(tmp_path: Path, command: str) -> None:
    with pytest.raises(ShellError, match="Nothing was started.*only the first line"):
        shell_run(root=tmp_path, cmd=command, runner=HostShellRunner(close_stdin=True))
    with pytest.raises(ConfigError, match="Nothing was started.*only the first line"):
        HostBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd=command)


@pytest.mark.usefixtures("on_windows")
@pytest.mark.parametrize(
    "command", ["echo one", "\necho one\n", "echo one\r\n", "  \r\necho one\n    "]
)
def test_line_breaks_around_one_line_leave_nothing_out(tmp_path: Path, command: str) -> None:
    result = shell_run(root=tmp_path, cmd=command, runner=HostShellRunner(close_stdin=True))
    assert (result["exit_code"], result["stdout"].strip()) == (0, "one")


@pytest.mark.parametrize(
    ("system", "shell"), [("Windows", r"C:\Tools\other-shell.exe"), ("Darwin", None)]
)
def test_other_shells_run_every_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str, shell: str | None
) -> None:
    monkeypatch.setattr(sandbox_runner.platform, "system", lambda: system)
    if shell is not None:
        monkeypatch.setenv("COMSPEC", shell)
    assert sandbox_runner.whole_host_command(SEVERAL_LINES) == SEVERAL_LINES
    if os.name == "nt":
        return  # the shell that runs it here is cmd.exe, whatever the names above say
    result = shell_run(root=tmp_path, cmd=SEVERAL_LINES, runner=HostShellRunner(close_stdin=True))
    assert result["stdout"].split() == ["one", "two"]


@pytest.mark.skipif(os.name != "nt", reason="asks the real cmd.exe")
def test_cmd_leaves_the_second_line_out(tmp_path: Path) -> None:
    done = subprocess.run(SEVERAL_LINES, shell=True, cwd=tmp_path, capture_output=True)
    assert (done.returncode, done.stdout.split()) == (0, [b"one"])
