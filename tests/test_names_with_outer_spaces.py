"""A space at the start or end of a name belongs to it: without it, it can be another file."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from alysis_code.agent.turn.read_cache import _same_batch_read_path_key
from alysis_code.agent_loop import AgentRuntimeError, build_tools
from alysis_code.approval_scope import _normalize_files
from alysis_code.config import AppConfig
from alysis_code.session_store import SessionStore
from alysis_code.unicode_text import path_as_named

# Windows leaves out spaces at the end of a name, so there is no such file there.
NAMES = [" Προσφορά.txt", *(["Προσφορά.txt "] if os.name != "nt" else [])]


@pytest.fixture
def tools(tmp_path: Path):
    root = tmp_path / "Έργο"
    root.mkdir()
    store = SessionStore(
        enabled=False,
        sessions_dir=tmp_path / "sessions",
        session_id="spaces",
        cwd=str(root),
        repo_root=None,
    )
    config = AppConfig(model="test-model")
    return root, build_tools(
        root=root, console=None, store=store, mode="auto", yes=True, cfg=config, no_log=True
    )


@pytest.mark.parametrize("name", NAMES)
def test_every_file_tool_takes_the_file_that_was_named(tools, name: str) -> None:
    root, tool = tools
    other = root / name.strip()
    other.write_text("the other\n", encoding="utf-8")
    (root / name).write_text("meant\n", encoding="utf-8", newline="\n")

    assert tool["fs_read"].run({"path": name})["content"] == "meant\n"
    edit = {"op": "replace", "target": "meant", "replacement": "changed"}
    tool["fs_edit"].run({"path": name, "edits": [edit]})
    assert (root / name).read_text(encoding="utf-8") == "changed\n"
    tool["fs_copy"].run({"source_path": name, "destination_path": "copy.txt"})
    assert (root / "copy.txt").read_text(encoding="utf-8") == "changed\n"
    assert tool["fs_delete"].run({"path": name})["path"] == name
    assert not (root / name).exists()

    # Asked a second time, it must not take the other one instead.
    for run, arguments in (
        ("fs_delete", {"path": name}),
        ("fs_delete", {"paths": [name]}),
        ("fs_move", {"source_path": name, "destination_path": "moved.txt"}),
    ):
        with pytest.raises(AgentRuntimeError, match="Not found"):
            tool[run].run(arguments)
    assert other.read_text(encoding="utf-8") == "the other\n"


@pytest.mark.parametrize("folder", [" Entwürfe", *(["Entwürfe "] if os.name != "nt" else [])])
def test_a_folder_keeps_its_spaces(tools, folder: str) -> None:
    root, tool = tools
    for name in (folder, folder.strip()):
        (root / name).mkdir()
    (root / folder / "eins.txt").write_text("1\n", encoding="utf-8")

    listed = tool["fs_list"].run({"root_path": folder})
    assert [entry["path"] for entry in listed["entries"]] == ["eins.txt"]
    tool["fs_write"].run({"path": f"{folder}/zwei.txt", "content": "2\n"})
    assert (root / folder / "zwei.txt").is_file()
    assert list((root / folder.strip()).iterdir()) == []


def test_spaces_that_belong_to_no_name_are_left_out(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")
    assert path_as_named(tmp_path, " a.txt\n") == "a.txt"
    assert path_as_named(tmp_path, " new.txt ") == "new.txt"
    assert path_as_named(tmp_path, f" {tmp_path / 'a.txt'} ") == str(tmp_path / "a.txt")
    assert path_as_named(tmp_path, "  ") == path_as_named(tmp_path, None) == ""


def test_an_answer_for_one_file_is_not_used_for_the_other(tmp_path: Path) -> None:
    keys = {_same_batch_read_path_key(root=tmp_path, raw_path=name) for name in ("α.md", " α.md")}
    assert len(keys) == 2
    assert _normalize_files(["α.md", " α.md", " "]) == (" α.md", "α.md")
