"""A Git command that ran where ``.git`` is held says in which form it could have written."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from alysis_code.sandbox_runner import BwrapShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.tools.shell import shell_run
from alysis_code.windows_mxc import WindowsMxcRunner

_LOCKED = "fatal: Unable to create '.git/index.lock': Permission denied\n"


def _runner(monkeypatch: pytest.MonkeyPatch, backend: str, *, code: int = 128, **settings):
    if backend == "bwrap":
        runner = BwrapShellRunner(**settings)
    else:
        runner = WindowsMxcRunner(
            ShellSandboxSettings(**{"filesystem_access": "workspace-write", **settings})
        )
    monkeypatch.setattr(
        type(runner),
        "run",
        lambda self, *, cmd, **_kwargs: subprocess.CompletedProcess(cmd, code, "", _LOCKED),
    )
    return runner


@pytest.mark.parametrize("backend", ["bwrap", "windows-mxc"])
@pytest.mark.parametrize(
    "command",
    [
        "npm test && git commit -m 'Προσθήκη'",
        "cd src; git add .",
        "git.exe commit -m \"$(cat <<'EOF'\nÄnderung\nEOF\n)\"",
        "/usr/bin/git switch -c neu | cat",
    ],
)
def test_a_held_git_command_says_how_it_can_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str, command: str
) -> None:
    result = shell_run(root=tmp_path, cmd=command, runner=_runner(monkeypatch, backend))

    assert result["stderr"] == _LOCKED
    policy = result["sandbox_policy"]
    assert (policy["backend"], policy["git_metadata"]) == (backend, "protected")
    assert "one literal command" in policy["guidance"] and "line breaks" in policy["guidance"]


@pytest.mark.parametrize("backend", ["bwrap", "windows-mxc"])
@pytest.mark.parametrize(
    "command", ["npm test && ls", "cat .git/HEAD; false", "gitk; my-git x", "ls digit git-crypt/"]
)
def test_another_failed_command_says_nothing_about_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str, command: str
) -> None:
    result = shell_run(root=tmp_path, cmd=command, runner=_runner(monkeypatch, backend))
    assert "sandbox_policy" not in result


def test_nothing_is_added_where_git_worked_or_could_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    both = "npm test && git commit -m x"
    worked = shell_run(root=tmp_path, cmd=both, runner=_runner(monkeypatch, "bwrap", code=0))
    # These forms had a writable .git, so their failure has another cause.
    alone, joined = (
        shell_run(root=tmp_path, cmd=cmd, runner=_runner(monkeypatch, "bwrap"))
        for cmd in ("git commit -m 'Título\n\n- línea'", "git add . && git commit -m 'Ändern'")
    )
    open_git = shell_run(
        root=tmp_path, cmd=both, runner=_runner(monkeypatch, "bwrap", protect_repo_meta=False)
    )
    assert not [r for r in (worked, alone, joined, open_git) if "sandbox_policy" in r]


def test_no_form_is_suggested_where_none_can_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner = _runner(monkeypatch, "bwrap", safe_git_writes=False)
    result = shell_run(root=tmp_path, cmd="git commit -m 'Ändern'", runner=runner)
    assert result["sandbox_policy"]["git_metadata"] == "protected"
    assert "literal command" not in result["sandbox_policy"]["guidance"]


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs Bubblewrap")
def test_the_suggested_form_works(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)  # which may ask for signed commits
    subprocess.run(["git", "init", "-q", "."], cwd=tmp_path, check=True)
    (tmp_path / "αρχείο.txt").write_text("α\n", encoding="utf-8")
    name = "git -c user.name=t -c user.email=t@t"
    runner = BwrapShellRunner()

    held = shell_run(root=tmp_path, cmd=f"true && git add . && {name} commit -m 'α'", runner=runner)
    if held["stderr"].startswith("bwrap:"):
        pytest.skip("Bubblewrap cannot start here")
    assert held["exit_code"] != 0 and held["sandbox_policy"]["git_metadata"] == "protected"
    for command in ("git add .", f"{name} commit -m 'Προσθήκη' -m '- α'"):
        assert shell_run(root=tmp_path, cmd=command, runner=runner)["exit_code"] == 0
