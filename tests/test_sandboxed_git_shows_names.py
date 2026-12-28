"""Git in a sandboxed command names files in their own letters, not as number codes."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from alysis_code import windows_toolchain
from alysis_code.git_native import safe_global_config
from alysis_code.macos_git import global_preferences
from alysis_code.sandbox_runner import BwrapShellRunner

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")
NAMES = ["τιμές.txt", "цены 1.txt", "価格.txt", "größe.txt"]


@pytest.fixture
def person(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    settings = home / ".gitconfig"
    settings.write_text("[user]\n\tname = Άννα\n", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: {})
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return settings


def _quotepath(way: str, folder: Path) -> str:
    """What Git reads from the settings a sandboxed command gets."""
    path = folder / "given"
    if way == "windows":
        safe_global_config(path)
    else:
        path.write_bytes(global_preferences(folder, git=shutil.which("git") or "git").config)
    asked = ["git", "config", "--file", os.fspath(path), "--get", "core.quotepath"]
    return subprocess.run(asked, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("way", ["windows", "linux and macos"])
def test_names_are_written_as_they_are_unless_the_person_says_otherwise(
    tmp_path: Path, person: Path, way: str
) -> None:
    assert _quotepath(way, tmp_path) == "false"

    (tmp_path / "given").unlink()
    person.write_text("[core]\n\tquotePath = true\n", encoding="utf-8")
    assert _quotepath(way, tmp_path) == "true"


@pytest.mark.skipif(
    shutil.which("bwrap") is None or os.environ.get("ALYSIS_RUN_LINUX_CONTAINMENT_TESTS") != "1",
    reason="set ALYSIS_RUN_LINUX_CONTAINMENT_TESTS=1 on a host with Bubblewrap",
)
@pytest.mark.parametrize("name", NAMES)
def test_a_command_shows_the_name(tmp_path: Path, person: Path, name: str) -> None:
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / name).write_text("1\n", encoding="utf-8")
    runner = BwrapShellRunner(profile="hardened", network="off", clear_env=True)

    done = runner.run(root=root, cwd=root, cmd="git ls-files --others | cat", timeout_s=30)

    assert done.stdout == f"{name}\n"
