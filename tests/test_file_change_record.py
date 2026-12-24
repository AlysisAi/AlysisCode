"""What a file step's record says once the step has ended, whichever way it ended."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from alysis_code.agent.file_change_record import FileChangeRecord, OwlFileOutcomes


class _Broke(BaseException):
    """Any way for a change to end early, a Stop included."""


def _change(record: FileChangeRecord, root: Path, paths, change) -> None:
    with record.change(root, paths):
        change()


def _fail() -> None:
    raise _Broke


def test_a_change_that_ran_to_its_end_is_made(tmp_path):
    record = FileChangeRecord()
    _change(record, tmp_path, ["σημείωση.txt"], (tmp_path / "σημείωση.txt").touch)
    assert (record.changed, record.undone) == ({"σημείωση.txt"}, set())
    assert record.settled and not record.nothing_changed


@pytest.mark.parametrize(
    "paths", [["ideas.txt"], ["ideas.txt", "missing/深い/note.txt"], ["folder"]]
)
def test_a_change_refused_with_its_files_as_they_were_changed_nothing(tmp_path, paths):
    (tmp_path / "ideas.txt").write_text("one", encoding="utf-8")
    (tmp_path / "folder").mkdir()
    record = FileChangeRecord()
    with pytest.raises(_Broke):
        _change(record, tmp_path, paths, _fail)
    assert record.nothing_changed


@pytest.mark.parametrize("case", ["replaced", "rewritten", "gone", "new", "new folder", "second"])
def test_a_change_that_broke_off_with_its_files_changed_is_not_settled(tmp_path, case):
    kept, other = tmp_path / "ideas.txt", tmp_path / "other.txt"
    kept.write_text("one", encoding="utf-8")
    other.write_text("two", encoding="utf-8")

    def replace() -> None:
        staged = tmp_path / "staged"
        staged.write_text("one", encoding="utf-8")
        os.replace(staged, kept)

    paths, change = {
        "replaced": (["ideas.txt"], replace),
        "rewritten": (["ideas.txt"], lambda: kept.write_text("one more", encoding="utf-8")),
        "gone": (["ideas.txt"], kept.unlink),
        "new": (["note.txt"], (tmp_path / "note.txt").touch),
        # The folder for the file was made, the file was not.
        "new folder": (["trips/note.txt"], (tmp_path / "trips").mkdir),
        "second": (["ideas.txt", "other.txt"], other.unlink),
    }[case]

    def broken() -> None:
        change()
        _fail()

    record = FileChangeRecord()
    with pytest.raises(_Broke):
        _change(record, tmp_path, paths, broken)
    assert not record.settled
    assert not record.nothing_changed


@pytest.mark.skipif(os.name == "nt", reason="Links need a privilege on Windows")
def test_a_change_to_what_a_named_link_leads_to_is_a_change(tmp_path):
    target = tmp_path / "ideas.txt"
    target.write_text("one", encoding="utf-8")
    (tmp_path / "link").symlink_to(target)
    record = FileChangeRecord()
    with pytest.raises(_Broke):
        _change(record, tmp_path, ["link"], _fail)
    assert record.nothing_changed

    def broken_off() -> None:
        target.write_text("one more", encoding="utf-8")
        raise _Broke

    with pytest.raises(_Broke):
        _change(record, tmp_path, ["link"], broken_off)
    assert not record.settled


def test_a_file_that_cannot_be_looked_at_is_never_said_to_be_unchanged(tmp_path, monkeypatch):
    def refuse(_path):
        raise PermissionError

    monkeypatch.setattr(os, "lstat", refuse)
    record = FileChangeRecord()
    with pytest.raises(_Broke):
        _change(record, tmp_path, ["ideas.txt"], _fail)
    assert not record.settled


def test_a_step_over_several_files_is_settled_only_when_each_of_its_changes_is(tmp_path):
    record = FileChangeRecord()
    _change(record, tmp_path, ["a.txt"], (tmp_path / "a.txt").touch)
    with pytest.raises(_Broke):
        _change(record, tmp_path, ["b.txt"], _fail)
    assert (record.changed, record.undone, record.settled) == ({"a.txt"}, {"b.txt"}, True)
    with pytest.raises(_Broke):

        def broken() -> None:
            (tmp_path / "c.txt").touch()
            _fail()

        _change(record, tmp_path, ["c.txt"], broken)
    assert (record.broken, record.undone, record.settled) == ({"c.txt"}, {"b.txt"}, False)


def _after(*steps) -> OwlFileOutcomes:
    """Each step: its tool, its arguments, the files it left as they were and those it changed."""
    outcomes = OwlFileOutcomes()
    for serial, (tool, arguments, left, changed) in enumerate(steps):
        record = FileChangeRecord()
        record.names([*left, *changed])
        record.changed |= set(changed)
        outcomes.record(
            call_id=f"{serial}", tool=tool, arguments=arguments, result="", changes=record
        )
    return outcomes


def _owed(*steps) -> list[str]:
    return [step.id for step in _after(*steps).undone()]


REFUSED = ("fs_edit", {"path": "a.txt", "edits": [{"target": "Bob", "replacement": ""}]})


@pytest.mark.parametrize(
    "later",
    [
        ("fs_edit", {"path": "a.txt", "edits": [{"target": "Alice", "replacement": ""}]}),
        ("fs_write", {"path": "a.txt", "content": "Κώστας"}),
        ("fs_delete", {"path": "a.txt"}),
    ],
)
def test_only_the_same_step_again_settles_one_that_changed_nothing(later):
    refused = (*REFUSED, ["a.txt"], [])
    assert _owed(refused, (*later, [], ["a.txt"])) == ["0"]
    assert _owed(refused, (*later, [], ["a.txt"]), (*REFUSED, [], ["a.txt"])) == []
    assert _owed(refused, refused) == ["1"]


def test_the_same_step_again_that_broke_off_settles_nothing():
    outcomes = _after((*REFUSED, ["a.txt"], []))
    broken = FileChangeRecord()
    broken.names(["a.txt"])
    broken.broken.add("a.txt")
    tool, arguments = REFUSED
    outcomes.record(call_id="1", tool=tool, arguments=arguments, result="", changes=broken)
    assert [step.id for step in outcomes.undone()] == ["0"]


def test_long_texts_stay_apart_and_leave_the_path_in():
    old = "παλιό " * 400
    edits = [
        {"edits": [{"target": old, "replacement": f"{old}{n}"}], "path": "α.txt"} for n in "12"
    ]
    outcomes = _after(("fs_edit", edits[0], ["α.txt"], []), ("fs_edit", edits[1], [], ["α.txt"]))
    first, second = (step["asked"] for step in outcomes.steps)
    assert first != second
    assert "α.txt" in first and len(first) < 1_500


def test_the_steps_come_in_order_with_what_each_was_asked_and_changed():
    outcomes = _after(
        (
            "fs_delete",
            {"paths": ["α.txt", "b.txt"], "description": "Σβήσιμο"},
            ["α.txt"],
            ["b.txt"],
        ),
        ("fs_mkdir", {"path": "σχέδια"}, [], ["σχέδια"]),
    )
    [step] = outcomes.undone()
    assert step.files == ("α.txt",)
    assert json.loads(step.entry) == {"tool": "fs_delete", "paths": ["α.txt", "b.txt"]}
    assert outcomes.steps == [
        {"id": "0", "asked": step.entry, "changed": ["b.txt"]},
        {"id": "1", "asked": '{"path": "σχέδια", "tool": "fs_mkdir"}', "changed": ["σχέδια"]},
    ]
