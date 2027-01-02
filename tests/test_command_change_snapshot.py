"""What a command changed is read from the whole workspace before and after it, so each file must be cheap."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from alysis_code.agent import verification
from alysis_code.agent.tools_assembly import _command_mutation_metadata
from alysis_code.agent.turn import snapshot
from alysis_code.agent.turn.snapshot import (
    _run_with_command_mutation_detection,
    _snapshot_workspace_for_command_mutation_detection,
)
from alysis_code.runtime_artifacts import is_runtime_artifact_path

KEPT = ("[locale]/page.tsx", "(draft)", "'quoted'.md", "Έγγραφα/αναφορά (1).txt", "a/target/notes")
MADE_BY_TOOLS = ("crate/target/debug/app", ".pytest_cache/v/x", "x/__pycache__/a.pyc")


def _workspace(root: Path, *, git: bool) -> None:
    for name in (*KEPT, *MADE_BY_TOOLS, "crate/Cargo.toml"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("before", encoding="utf-8")
    if git:
        subprocess.run(["git", "init", "-q", str(root)], check=True)


@pytest.mark.parametrize("git", [True, False])
def test_a_command_is_seen_to_change_files_whatever_their_names(tmp_path: Path, git: bool) -> None:
    _workspace(tmp_path, git=git)

    def command() -> None:
        for name in (*KEPT, *MADE_BY_TOOLS):
            (tmp_path / name).write_text("changed by it", encoding="utf-8")

    _, changed = _run_with_command_mutation_detection(
        root=tmp_path, enabled=True, operation=command
    )
    assert changed == sorted(KEPT)


@pytest.mark.parametrize("git", [True, False])
def test_an_ignored_folder_keeps_its_exact_name(tmp_path: Path, git: bool) -> None:
    _workspace(tmp_path, git=git)
    _, changed = _run_with_command_mutation_detection(
        root=tmp_path,
        enabled=True,
        ignored_paths=[tmp_path / "[locale]"],
        operation=lambda: (tmp_path / KEPT[0]).write_text("changed", encoding="utf-8"),
    )
    assert changed == []


@pytest.mark.parametrize("git", [True, False])
def test_more_files_ask_for_no_more_real_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: bool
) -> None:
    # On Windows a real path opens the file and every folder above it. Asked for several times per
    # file, it took most of a minute around each command in a folder with 11,000 files.
    asked = 0
    real = os.path.realpath

    def counted(*args, **kwargs):
        nonlocal asked
        asked += 1
        return real(*args, **kwargs)

    _workspace(tmp_path, git=git)
    monkeypatch.setattr(os.path, "realpath", counted)
    _snapshot_workspace_for_command_mutation_detection(tmp_path)
    few, asked = asked, 0
    for number in range(50):
        path = tmp_path / f"more-{number}" / "file.txt"
        path.parent.mkdir()
        path.write_text("x", encoding="utf-8")
    assert len(_snapshot_workspace_for_command_mutation_detection(tmp_path)) == 50 + len(KEPT) + 1
    assert asked == few


def test_a_change_that_keeps_size_and_time_is_seen(tmp_path: Path) -> None:
    _workspace(tmp_path, git=True)
    path = tmp_path / KEPT[3]
    stamp = path.stat()

    def replace_it() -> None:
        other = path.with_name("other")
        other.write_text("BEFORE", encoding="utf-8")
        os.replace(other, path)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    _, changed = _run_with_command_mutation_detection(
        root=tmp_path, enabled=True, operation=replace_it
    )
    assert changed == [KEPT[3]]


def _moves(root: Path, operation: Callable[[], object]) -> dict[str, str | None]:
    """Each path a command changed, with where its file is now if the command moved it."""
    standing: dict[str, str] = {}
    _, touched = _run_with_command_mutation_detection(
        root=root, enabled=True, operation=operation, pre_snapshot_sink=standing.update
    )
    found = _command_mutation_metadata(
        root=root, touched_repo_paths=touched, standing_before=standing
    )
    return {item["path"]: item.get("moved_to") for item in found["mutation_path_classifications"]}


def _files(folder: Path, sizes: dict[str, int]) -> None:
    folder.mkdir()
    for name, size in sizes.items():
        (folder / name).write_text("x" * size, encoding="utf-8")
        os.utime(folder / name, ns=(10**18, 10**18))


def test_a_file_that_is_gone_is_found_under_the_first_new_name_it_can_have(tmp_path: Path) -> None:
    _files(tmp_path / "φωτο", {"α": 1, "β": 1, "γ": 2, "weg": 3, "bleibt": 1})

    def command() -> None:
        (tmp_path / "φωτο" / "weg").unlink()
        (tmp_path / "neu").mkdir()
        for name in "αβγ":
            os.rename(tmp_path / "φωτο" / name, tmp_path / "neu" / name)
        # It is still there, so nothing moved it, though a new file looks like what it was.
        (tmp_path / "φωτο" / "bleibt").write_text("changed", encoding="utf-8")

    assert _moves(tmp_path, command) == {
        "neu/α": None,
        "neu/β": None,
        "neu/γ": None,
        "φωτο/bleibt": None,
        "φωτο/weg": None,
        "φωτο/α": "neu/α",
        "φωτο/β": "neu/α",
        "φωτο/γ": "neu/γ",
    }


def test_a_folder_of_more_files_is_no_more_work_for_each_when_it_is_renamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = 0

    class Signature(str):
        def split(self, *args, **kwargs):
            nonlocal read
            read += 1
            return super().split(*args, **kwargs)

    sign = snapshot._workspace_snapshot_signature
    monkeypatch.setattr(
        snapshot,
        "_workspace_snapshot_signature",
        lambda *args, **kwargs: (
            None if (found := sign(*args, **kwargs)) is None else Signature(found)
        ),
    )
    _files(tmp_path / "photos", {f"{number:03}": number for number in range(200)})
    moves = _moves(tmp_path, lambda: os.rename(tmp_path / "photos", tmp_path / "archive"))
    assert {old: new for old, new in moves.items() if new} == {
        f"photos/{number:03}": f"archive/{number:03}" for number in range(200)
    }
    assert read <= 3 * len(moves)


def test_own_files_are_not_each_searched_for_in_a_command_that_names_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    searched = 0
    search = re.search

    def counted(*args, **kwargs):
        nonlocal searched
        searched += 1
        return search(*args, **kwargs)

    monkeypatch.setattr(verification.re, "search", counted)
    own = {f"δοκιμή/{number}.txt" for number in range(1_000)}
    state = verification.TurnExecutionState(True, turn_own_paths=set(own))
    verification._note_own_files_of_a_command(state, "git status", made={"a.log"}, moved={})
    assert state.turn_own_paths == own
    assert searched <= 10
    # A command that runs one of them still makes its files for Alysis.
    verification._note_own_files_of_a_command(state, "cat δοκιμή/7.txt", made={"b"}, moved={})
    assert state.turn_own_paths == own | {"b"}


@pytest.mark.parametrize(
    ("path", "made_by_tools"),
    [
        (".git/config", True),
        ("./.git//config", True),
        ("a\\__pycache__\\b", True),
        ("Έγγραφα/x.pyc", True),
        ("a/.git/config", False),
        ("/.git/config", False),
        ("..", False),
        (".", False),
        ("/", False),
        ("", False),
    ],
)
def test_what_tools_make_is_known_by_its_path(path: str, made_by_tools: bool) -> None:
    assert is_runtime_artifact_path(path) is made_by_tools
