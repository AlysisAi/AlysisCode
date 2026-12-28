"""Git's answers name files in their own letters, not as number codes."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from alysis_code.tools.git import git_apply_patch, git_diff, git_history, git_status


@pytest.mark.parametrize("name", ["τιμές.txt", "цены.txt", "価格 1.txt", "größe.txt"])
def test_status_diff_and_history_show_the_name(tmp_path: Path, name: str) -> None:
    def git(*args: str) -> None:
        who = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    (tmp_path / name).write_text("1\n", encoding="utf-8", newline="\n")
    git("add", ".")
    git("commit", "-qm", "first")
    (tmp_path / name).write_text("2\n", encoding="utf-8", newline="\n")

    assert name in git_status(root=tmp_path)["status"]
    diff = git_diff(root=tmp_path)["diff"]
    assert f"a/{name}" in diff
    assert name in str(git_history(root=tmp_path, mode="show", ref="HEAD"))

    # A diff it showed can be given back as a patch.
    (tmp_path / name).write_text("1\n", encoding="utf-8", newline="\n")
    git_apply_patch(root=tmp_path, patch=diff)
    assert (tmp_path / name).read_text(encoding="utf-8") == "2\n"
