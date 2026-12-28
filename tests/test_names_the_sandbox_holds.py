"""A listing says which names only the sandbox holds, so that nobody is told about them."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from alysis_code.sandbox_runner import BwrapShellRunner, HostShellRunner
from alysis_code.tools.shell import shell_run

BWRAP = BwrapShellRunner(profile="hardened", network="off", clear_env=True)
LISTINGS = {
    "ls -la": "drwxr-xr-x 2 a a 4096 Feb  3  2001 .\ndrwxr-xr-x 2 a a 4096 Feb  3  2001 .git\n",
    "ls -laR": "/workspace/Έγγραφα:\n.\n..\n\n/workspace/.git:\n.\n..\n",
    "find": "./φωτογραφία.jpg\n./.git\n",
    "Windows": "d--h--  03.02.2001  00:00    .git   \r\n-a----  03.02.2001  00:00  7 ä.txt\r\n",
}


def _run(root: Path, runner: object, stdout: str, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setattr(
        type(runner), "run", lambda *_a, **_k: subprocess.CompletedProcess("", 0, stdout, "")
    )
    return shell_run(root=root, cmd="list", runner=runner)


@pytest.mark.parametrize("stdout", LISTINGS.values(), ids=LISTINGS)
def test_a_listed_name_that_is_not_there_is_said_to_be_held(
    tmp_path: Path, stdout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    note = _run(tmp_path, BWRAP, stdout, monkeypatch)["held_names"]
    assert "has no .git:" in note

    (tmp_path / ".git").mkdir()
    assert "held_names" not in _run(tmp_path, BWRAP, stdout, monkeypatch)


@pytest.mark.parametrize("stdout", ["see .git/config\n", "my.git\n", "a .gitignore\n", "ä.txt\n"])
def test_other_output_gets_no_note(
    tmp_path: Path, stdout: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "held_names" not in _run(tmp_path, BWRAP, stdout, monkeypatch)


def test_without_a_sandbox_nothing_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run(tmp_path, HostShellRunner(), LISTINGS["find"], monkeypatch)
    assert "held_names" not in result


@pytest.mark.skipif(
    shutil.which("bwrap") is None or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1",
    reason="set ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1 on a host with Bubblewrap",
)
def test_a_real_listing(tmp_path: Path) -> None:
    (tmp_path / "τιμές.txt").write_text("1", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("1", encoding="utf-8")

    result = shell_run(root=tmp_path, cmd="ls -la", runner=BWRAP)

    held = result["held_names"]
    for name in (".git", ".alysis"):
        assert (name in result["stdout"]) == (name in held)
    assert "CLAUDE.md" not in held
