"""File tools say that a path is a folder, and don't call an ordinary mistake a refusal."""

from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from test_one_card_for_a_new_outside_file import _Chat, _Person

from alysis_code.agent.tools_assembly import build_tools
from alysis_code.config import AppConfig
from alysis_code.session_store import SessionStore


def _tools(root: Path):
    return build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        store=SessionStore(
            enabled=False,
            sessions_dir=root.parent / "sessions",
            session_id="s",
            cwd=str(root),
            repo_root=str(root),
        ),
        mode="auto",
        yes=True,
        cfg=AppConfig(model="test"),
        non_interactive=True,
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made = tmp_path / "έργο"
    (made / "Αρχείο" / "旧").mkdir(parents=True)
    (made / "Αρχείο" / "旧" / "x.txt").write_text("x", encoding="utf-8")
    (made / "τιμές.csv").write_text("α;1\n", encoding="utf-8")
    return made


@pytest.mark.parametrize("tool", ["fs_move", "fs_copy"])
@pytest.mark.parametrize("given", ["Αρχείο", "Αρχείο/"])
@pytest.mark.parametrize("overwrite", [False, True])
def test_a_folder_as_the_new_place_is_answered_with_a_path_that_works(
    root, tool, given, overwrite
) -> None:
    tools = _tools(root)
    call = {"source_path": "τιμές.csv", "destination_path": given, "overwrite": overwrite}
    with pytest.raises(Exception, match="is a folder") as failure:
        tools[tool].run(call)
    assert "Αρχείο/τιμές.csv" in str(failure.value)
    assert (root / "τιμές.csv").exists()
    tools[tool].run({**call, "destination_path": "Αρχείο/τιμές.csv"})
    assert (root / "Αρχείο" / "τιμές.csv").read_text(encoding="utf-8") == "α;1\n"


@pytest.mark.parametrize("tool", ["fs_move", "fs_copy"])
def test_a_whole_folder_is_left_to_a_command(root, tool) -> None:
    with pytest.raises(Exception, match=r"Αρχείο is a folder.*one shell command"):
        _tools(root)[tool].run({"source_path": "Αρχείο", "destination_path": "νέο"})
    assert (root / "Αρχείο" / "旧" / "x.txt").exists() and not (root / "νέο").exists()


def test_reading_a_folder_says_how_to_list_it(root) -> None:
    tools = _tools(root)
    with pytest.raises(Exception, match=r"Αρχείο/旧 is a folder.*fs_list.*root_path"):
        tools["fs_read"].run({"path": "Αρχείο/旧"})
    assert "x.txt" in str(tools["fs_list"].run({"root_path": "Αρχείο/旧", "globs": ["*"]}))


def test_a_folder_that_windows_refuses_to_open_as_a_file_is_held_as_one(root, monkeypatch) -> None:
    from alysis_code import host_file_handles as handles
    from alysis_code.host_file_policy import HostFilePolicy

    refused = root / "κλειδωμένο.txt"
    refused.write_text("x", encoding="utf-8")
    opened: list[tuple[Path, bool]] = []

    def as_windows(path: Path, *, directory: bool, deny_writes: bool = False):
        # A folder opened as a file gets the same error as a file one may not read.
        if not directory and (path.is_dir() or path == refused):
            raise PermissionError(13, "Access is denied")
        opened.append((path, directory))
        return len(opened), path

    closed: list[int] = []
    system = SimpleNamespace(name="nt", path=os.path)
    monkeypatch.setattr(handles, "os", system)
    monkeypatch.setattr(handles, "_windows_open", as_windows, raising=False)
    kernel = SimpleNamespace(CloseHandle=closed.append)
    monkeypatch.setattr(handles, "_kernel", kernel, raising=False)
    action = handles.FileAction(HostFilePolicy.capture(), readonly=True)
    folder = root / "Αρχείο" / "旧"
    action.admit(folder)
    assert (folder, True) in opened and (folder, False) not in opened
    with pytest.raises(PermissionError):
        action.admit(refused)
    action.close()
    assert sorted(closed) == list(range(1, len(opened) + 1))


def test_a_missing_file_is_not_called_a_refusal(root) -> None:
    tools = _tools(root)
    for tool, call in (
        ("fs_move", {"source_path": "λείπει", "destination_path": "q"}),
        ("fs_copy", {"source_path": "λείπει", "destination_path": "q"}),
        ("fs_delete", {"path": "λείπει"}),
    ):
        with pytest.raises(Exception, match="λείπει") as failure:
            tools[tool].run(call)
        assert "refused" not in str(failure.value).lower()


def test_outside_the_project_the_answer_keeps_the_whole_path(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    old = chat.outside / "旧"
    old.mkdir()
    (chat.outside / "α.txt").write_text("x", encoding="utf-8")
    call = {"source_path": str(chat.outside / "α.txt"), "destination_path": str(old)}
    with pytest.raises(Exception, match="is a folder") as failure:
        chat.tools["fs_move"].run(call)
    assert f"{old}/α.txt" in str(failure.value)
    assert "fs_move" not in chat.person.kinds
