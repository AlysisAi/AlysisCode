from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from alysis_code.agent.tools_assembly import build_tools
from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect
from alysis_code.config import AppConfig
from alysis_code.session_store import SessionStore
from alysis_code.tools.errors import GitError
from alysis_code.tools.registry import summarize_tool_output_chunk
from alysis_code.workspace_context import lies_outside_git


@pytest.fixture(autouse=True)
def _no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")


def _tools(root: Path) -> dict:
    return build_tools(
        root=root,
        console=Console(file=io.StringIO(), force_terminal=False),
        store=SessionStore(
            enabled=False,
            sessions_dir=root.parent / "sessions",
            session_id="no-git",
            cwd=str(root),
            repo_root=str(root),
        ),
        mode="auto",
        yes=True,
        cfg=AppConfig(model="test-model"),
        non_interactive=True,
    )


@pytest.mark.parametrize("name", ["git_status", "git_diff"])
def test_a_folder_without_git_is_an_answer_and_no_failed_step(tmp_path: Path, name: str) -> None:
    root = tmp_path / "Τιμολόγια 2026"
    root.mkdir()
    result = _tools(root)[name].run({})

    assert result["repository"] is False
    assert "error" not in result
    assert "isn't in a Git repository" in result["note"]
    assert summarize_tool_output_chunk(name, json.dumps(result)) == (
        "This folder isn't in a Git repository."
    )


def test_where_git_has_nothing_to_show_no_changes_count_as_reviewed(tmp_path: Path) -> None:
    state = TurnExecutionState(execution_requested=True)
    state.note_material_edit()
    for result, stale in (({"repository": False}, True), ({"diff": ""}, False)):
        _record_tool_effect(
            root=tmp_path,
            state=state,
            tool_name="git_diff",
            arguments={},
            status="completed",
            result=result,
            known_verification_commands=None,
        )
        assert state.diff_review_is_stale() is stale


def test_git_answers_as_soon_as_the_folder_has_a_repository(tmp_path: Path) -> None:
    root = tmp_path / "Έργο"
    root.mkdir()
    tools = _tools(root)
    assert tools["git_status"].run({})["repository"] is False

    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "νέο.txt").write_text("α\n", encoding="utf-8")

    assert "?? " in tools["git_status"].run({})["status"]


def test_a_damaged_repository_stays_a_failure(tmp_path: Path) -> None:
    root = tmp_path / "project"
    (root / ".git").mkdir(parents=True)

    with pytest.raises(GitError, match="not a git repository"):
        _tools(root)["git_status"].run({})


def test_only_a_place_with_no_sign_of_git_lies_outside_it(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "κάτω"
    plain.mkdir(parents=True)
    assert lies_outside_git(plain)

    linked = tmp_path / "linked" / "κάτω"
    linked.mkdir(parents=True)
    (tmp_path / "linked" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    assert not lies_outside_git(linked)

    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    assert not lies_outside_git(bare)
