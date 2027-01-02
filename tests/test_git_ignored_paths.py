"""What Git ignores is asked in one way everywhere, and an ignore file from Windows hides no folder."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from alysis_code.cli_impl.workspace_file_index import scan_workspace
from alysis_code.git_safe import (
    build_git_cmd,
    build_git_process_env,
    check_ignore_input,
    check_ignore_output,
)
from alysis_code.ide.change_ledger import ChangeLedger
from alysis_code.tools.fs import fs_list

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs Git")


def _project(root: Path, rules: list[str], files: list[str], *, line_end: str = "\r\n") -> None:
    (root / ".gitignore").write_bytes("".join(rule + line_end for rule in rules).encode())
    for name in files:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")


@pytest.mark.parametrize("line_end", ["\n", "\r\n"])
@pytest.mark.parametrize("repository", [False, True])
def test_the_file_list_keeps_folders_with_windows_line_ends(tmp_path, repository, line_end):
    if repository:
        subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    _project(
        tmp_path,
        ["ausgabe/", "", "*.log", "", "docs/*", "!docs/wichtig.md"],
        [
            "κώδικας/μέσα/αρχείο.py",
            "ausgabe/a.txt",
            # A rule for a folder leaves a file of that name alone.
            "tools/ausgabe",
            "docs/wichtig.md",
            "docs/rest.md",
            "x.log",
        ],
        line_end=line_end,
    )
    snapshot = scan_workspace(tmp_path)
    assert not snapshot.unavailable and not snapshot.truncated
    assert set(snapshot.paths) == {
        ".gitignore",
        "docs/",
        "docs/wichtig.md",
        "tools/",
        "tools/ausgabe",
        "κώδικας/",
        "κώδικας/μέσα/",
        "κώδικας/μέσα/αρχείο.py",
    }


@pytest.mark.skipif(os.name == "nt", reason="Windows allows no colon in a file name")
def test_a_name_that_reads_like_a_pattern_stops_no_list(tmp_path):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    _project(tmp_path, ["*.log", "/privat/"], [":!σημείωση.txt", ":(x)a.log", "a.txt", "privat/b"])
    assert set(scan_workspace(tmp_path).paths) == {".gitignore", ":!σημείωση.txt", "a.txt"}
    listed = fs_list(root=tmp_path)
    assert {entry["path"] for entry in listed["entries"]} == {
        ".gitignore",
        ":!σημείωση.txt",
        "a.txt",
    }


def test_the_answer_names_the_paths_as_they_were_asked(tmp_path):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    _project(tmp_path, ["build/", ""], ["build/a", "src/a", "Übung/build/b"])
    paths = ["build/", "src/", "src/a", "Übung/", "Übung/build", "build/a"]
    asked = subprocess.run(
        build_git_cmd(tmp_path, ["check-ignore", "--no-index", "--stdin", "-z"]),
        input=check_ignore_input(paths),
        capture_output=True,
        env=build_git_process_env(),
    )
    assert check_ignore_output(asked.stdout, paths) == {"build", "Übung/build", "build/a"}


def test_a_restore_point_gets_an_answer_about_ignored_files(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    ignored, others = ["σημειώσεις.log", "[id]/x.log", "geheim/a"], ["[id]/seite.tsx", "a.txt"]
    _project(root, ["*.log", "geheim/"], [*ignored, *others], line_end="\n")
    ledger = ChangeLedger(root, storage_root=tmp_path / "storage")
    ledger.capture("chat", kind="baseline", turn_id=None, paths=())
    assert ledger._ignored([*ignored, *others]) == set(ignored)
