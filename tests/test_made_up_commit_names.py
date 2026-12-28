"""A name for commits that a command gives to Git is something the person should hear about."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from alysis_code.agent.model_results import result_for_model
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.tools.shell import _commit_name_note, shell_run


@pytest.mark.parametrize(
    "command",
    [
        "git -c user.name='Ζωή' -c user.email=zoe@example.invalid commit -m x",
        'git -c "user.name=小林" commit -m x',
        "git add -A; git config --local user.email 'a@example.invalid'; git commit -m x",
        "$env:GIT_AUTHOR_NAME = 'Żaneta'; git commit -m x",
        "GIT_COMMITTER_EMAIL=a@example.invalid git commit -m x",
    ],
)
def test_a_name_given_to_git_is_pointed_out(command):
    assert "tell them which one" in _commit_name_note(command)["commit_name"]


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m 'user.name = Ζωή'",
        "git config user.name",
        "git config --get user.email && git status",
        "git -c core.quotepath=false log",
        "grep -c user.name= notes.txt",
    ],
)
def test_other_commands_are_not(command):
    assert _commit_name_note(command) == {}


def test_the_model_reads_it_with_the_commit_and_not_after_a_failure(tmp_path: Path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "λίστα.txt").write_text("γάλα", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    named = "git -c user.name=A -c user.email=a@example.invalid commit --no-gpg-sign -m x"

    def seen(command):
        result = shell_run(root=tmp_path, cmd=command, runner=HostShellRunner(), timeout_s=30)
        return result_for_model("shell_run", result, {"cmd": command})

    done = seen(named)
    assert done["exit_code"] == 0 and "commit_name" in done
    assert "commit_name" not in seen(named)  # Nothing left to commit.
