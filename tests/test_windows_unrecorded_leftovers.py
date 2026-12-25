"""Empty entries an earlier engine left in a project, and what must never be taken for them."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from alysis_code.windows_mxc_reservations import _ONLY_ALYSIS as _ALYSIS_ONLY
from alysis_code.windows_mxc_reservations import ForegroundRecords, records_folder
from alysis_code.windows_mxc_reservations import unrecorded_leftovers as leftovers
from alysis_code.windows_sandbox import protected_project_names

NAMES = protected_project_names()
FILES = {"AGENTS.md", "CLAUDE.md", "CONVENTIONS.md"}


def _entries():
    return {"/".join(parts[:end]) for parts in NAMES for end in range(1, len(parts) + 1)}


@pytest.fixture
def project(tmp_path):
    """A project with everything one interrupted command leaves."""
    root = tmp_path / "Έγγραφα"
    root.mkdir()
    (root / "σημειώσεις.txt").write_text("της Μαρίας", encoding="utf-8")
    for name in FILES:
        (root / name).touch()
    for parts in NAMES:
        # Left by the sandbox as .agents and .claude only: their skills lie below them.
        if parts[0] not in FILES and parts not in {(".agents", "skills"), (".claude", "skills")}:
            root.joinpath(*parts).mkdir(parents=True, exist_ok=True)
    return root


def _found(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in leftovers(root, NAMES)}


def _made_at(path: Path, when: float) -> None:
    os.utime(path, (when, when))


ALL = _entries() - {".agents/skills", ".claude/skills"}


def test_everything_the_interrupted_command_made_is_found_parents_first(project):
    found = leftovers(project, NAMES)
    assert _found(project) == ALL
    assert found.index(project / ".github") < found.index(project / ".github" / "skills")


@pytest.mark.parametrize("name", [".git", ".claude", ".codex"])
def test_a_folder_with_something_in_it_is_the_persons(project, name):
    (project / name / "config").write_text("δικό μου", encoding="utf-8")
    assert _found(project) == ALL - {name}


def test_a_file_with_text_is_the_persons(project):
    (project / "CLAUDE.md").write_text("使用中文回答", encoding="utf-8")
    assert _found(project) == ALL - {"CLAUDE.md"}


def test_an_empty_entry_from_another_moment_is_the_persons(project):
    _made_at(project / "AGENTS.md", time.time() - 60)
    _made_at(project / ".git", time.time() - 3600)
    assert _found(project) == ALL - {"AGENTS.md", ".git"}


def test_the_persons_github_folder_stays(project):
    (project / ".github" / "workflows").mkdir()
    assert _found(project) == ALL - {".github"}


@pytest.mark.parametrize("mark", [".alysis", ".sylliptor", ".alysis_skills"])
def test_without_all_of_alysis_own_empty_folders_nothing_is_taken(project, mark):
    (project / mark / "note").touch()
    assert _found(project) == set()
    (project / mark / "note").unlink()
    (project / mark).rmdir()
    assert _found(project) == set()


def test_only_entries_without_content_ever_go(project):
    """Whatever a person has under these names, made in the same moment, is still there."""
    kept = {}
    for parts in NAMES:
        path = project.joinpath(*parts)
        if parts[0] in _ALYSIS_ONLY:
            continue
        path = path if path.is_file() else path / "σημείωση.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("δικό μου", encoding="utf-8")
        kept[path] = "δικό μου"
    assert _found(project) == set(_ALYSIS_ONLY)
    for path in reversed(leftovers(project, NAMES)):
        path.rmdir()
    assert {path: path.read_text(encoding="utf-8") for path in kept} == kept


def test_links_are_never_taken(project, tmp_path):
    (project / ".codex").rmdir()
    (tmp_path / "elsewhere").mkdir()
    try:
        (project / ".codex").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("links need a permission here")
    assert _found(project) == ALL - {".codex"}


def test_a_command_records_what_it_made_until_it_has_removed_it(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    root = tmp_path / "έργο"
    root.mkdir()
    entry = (root / "AGENTS.md", (1, b"id"), False)

    def recorded():
        folder = records_folder(root)
        return len(list(folder.iterdir())) if folder.exists() else 0

    records = ForegroundRecords([root])
    records.remember([entry])
    assert recorded() == 1
    records.close([])
    assert recorded() == 0
    # Something had it open: the record stays for the next command or engine.
    records.remember([entry])
    records.close([entry])
    assert recorded() == 1


def test_a_command_runs_when_its_record_cannot_be_written(tmp_path, monkeypatch):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    records = ForegroundRecords([tmp_path])
    records.remember([(tmp_path / "AGENTS.md", (1, b"id"), False)])
    records.close([])
