"""An engine that is ended by force between any two steps leaves none of its names behind.

On Windows with the real calls, elsewhere with ``windows_reservations_stand_in``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from alysis_code import windows_mxc_reservations as registry

if os.name != "nt":
    from tests import windows_reservations_stand_in as stand_in

_ENGINE = """
import os, sys
from pathlib import Path
if os.name != "nt":
    from tests import windows_reservations_stand_in
    windows_reservations_stand_in.install()
from alysis_code import _windows_git_reservations as made, windows_mxc_reservations as registry
import alysis_code.sandbox_bookkeeping, dulwich.repo  # imported later otherwise, as steps of their own

kind, end_at, root, *paths = sys.argv[1:]
root, left = Path(root), int(end_at)

def step(*_):
    global left
    left -= 1
    if left == 0:
        os._exit(9)

real_open = made._Api.open_relative
def open_relative(self, *args, **options):
    step()
    handle = real_open(self, *args, **options)
    step()
    return handle
made._Api.open_relative = open_relative
CHANGES = {"open", "os.mkdir", "os.remove", "os.rename", "os.rmdir"}
sys.addaudithook(lambda event, _: step() if event in CHANGES else None)

records = registry.ForegroundRecords([root])
reservations = made.GitReservations(on_made=records.remember, on_planned=records.plan)
reservations.reserve(root, paths)
if kind == "foreground":
    step()  # the command itself
    records.close(reservations.close())
else:
    running = registry.BackgroundRecord(root, reservations.detach())
    records.close([])
    step()
    running.let_go()
    registry.remove_unheld_reservations(root)
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    if os.name != "nt":
        stand_in.install(monkeypatch.setitem, lambda *a: monkeypatch.setattr(*a, raising=False))
        # A module that an earlier test imported keeps what it found then.
        monkeypatch.delitem(sys.modules, "alysis_code._windows_git_reservations", raising=False)
    root = (tmp_path / "έργο").resolve()
    (root / ".github").mkdir(parents=True)
    (root / "README.md").write_text("the person's file\n", encoding="utf-8")
    (root / "GEMINI.md").touch()
    yield root
    if os.name != "nt":
        sys.modules.pop("alysis_code._windows_git_reservations", None)


def _protected(root: Path) -> list[str]:
    folders = (".git", ".claude", ".github/skills", ".codex/skills")
    return [
        *(str(root.joinpath(*name.split("/"))) + os.sep for name in folders),
        *(str(root / name) for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md")),
    ]


def _names(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*")}


def _run_until(end_at: int, root: Path, kind: str = "foreground") -> bool:
    """Whether the engine was ended before it was done."""
    source = Path(registry.__file__).parents[1]
    ended = subprocess.run(
        [sys.executable, "-c", _ENGINE, kind, str(end_at), str(root), *_protected(root)],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join((str(source), str(Path(__file__).parents[1]))),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ended.returncode in {0, 9}, ended.stderr
    return ended.returncode == 9


@pytest.mark.parametrize("kind", ["foreground", "background"])
def test_nothing_stays_wherever_the_engine_is_ended(project, kind):
    before = _names(project)
    left_something = 0
    for end_at in range(1, 1000):
        ended = _run_until(end_at, project, kind)
        left_something += _names(project) != before
        registry.remove_unheld_reservations(project)
        assert _names(project) == before, f"ended at step {end_at}"
        assert not registry.records_folder(project).exists() or not ended
        if not ended:
            break
    else:
        pytest.fail("the engine never got to its end")
    assert left_something > 10


def _ended_while_making(project: Path) -> set[str]:
    """End the engine after its first entries, before it has recorded any."""
    before = _names(project)
    for end_at in range(1, 1000):
        assert _run_until(end_at, project)
        if len(made := _names(project) - before) >= 5:
            return made
        registry.remove_unheld_reservations(project)
    raise AssertionError("no entries were made")


def test_what_the_person_puts_into_a_planned_name_stays(project):
    before = _names(project)
    made = _ended_while_making(project)
    assert {".git", ".codex", ".codex/skills"} <= made
    (project / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (project / ".codex" / "config.toml").touch()
    (project / "AGENTS.md").write_text("用中文回答", encoding="utf-8")
    registry.remove_unheld_reservations(project)
    assert _names(project) == before | {
        ".git",
        ".git/HEAD",
        ".codex",
        ".codex/config.toml",
        "AGENTS.md",
    }


def test_an_empty_entry_the_person_makes_later_stays(project):
    before = _names(project)
    _ended_while_making(project)
    later = time.time() + 60
    (project / "CLAUDE.md").touch()
    os.utime(project / "CLAUDE.md", (later, later))
    registry.remove_unheld_reservations(project)
    assert _names(project) == before | {"CLAUDE.md"}


def test_a_plan_names_nothing_outside_its_project(project, tmp_path):
    other = tmp_path / "other"
    other.touch()
    folder = registry.records_folder(project)
    for path in (other, project, project / ".." / "other"):
        folder.mkdir(parents=True)
        plan = {"workspace": str(project), "at": time.time(), "planned": [[str(path), False]]}
        (folder / "0.json").write_text(json.dumps(plan), encoding="utf-8")
        assert registry.remove_unheld_reservations(project) == []
    assert other.exists() and project.exists()


def test_nothing_is_written_when_no_name_is_missing(project, monkeypatch):
    from alysis_code._windows_git_reservations import GitReservations

    records = registry.ForegroundRecords([project])
    holding = GitReservations(on_made=records.remember, on_planned=records.plan)
    holding.reserve(project, _protected(project))
    planned = []
    second = GitReservations(on_planned=planned.append)
    second.reserve(project, _protected(project))
    assert planned == [] and second.created == []
    second.close()
    records.close(holding.close())
