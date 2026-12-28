"""What changed between two turns is the person's, and an undo leaves it alone."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code.ide import change_ledger, stdio_bridge
from alysis_code.ide.change_ledger import (
    ChangeLedger,
    ChangeLedgerError,
    StaleWorkspaceError,
    TurnFiles,
)

SESSION = "session-1"


def _workspace(tmp_path: Path, **files: str) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name, content in files.items():
        (workspace / f"{name}.md").write_text(content, encoding="utf-8")
    return workspace


def _ledger(workspace: Path, **kwargs: int) -> ChangeLedger:
    return ChangeLedger(workspace, storage_root=workspace.parent / "external", **kwargs)


def _first_turn(ledger: ChangeLedger, session: str = SESSION) -> str:
    """A chat that has already changed one file, so its first restore point is in the past."""
    ledger.begin_turn(session)
    aside = ledger.workspace_root / f"aside-{session}.md"
    aside.write_text("by the model\n", encoding="utf-8")
    return ledger.capture(session, turn_id="turn-1", paths=(aside.name,)).checkpoint_id


def test_undo_and_redo_keep_what_the_person_wrote_in_the_same_file(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="πρωί\n")
    notes = workspace / "notes.md"
    ledger = _ledger(workspace)
    _first_turn(ledger)

    notes.write_text("πρωί\nένα απόγευμα δικό μου\n", encoding="utf-8")
    ledger.begin_turn(SESSION)
    notes.write_text("Πρωί\nένα απόγευμα δικό μου\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))

    assert [record.path for record in turn.changes] == ["notes.md"]
    ledger.revert(SESSION, turn.checkpoint_id)
    assert notes.read_text(encoding="utf-8") == "πρωί\nένα απόγευμα δικό μου\n"
    ledger.redo(SESSION)
    assert notes.read_text(encoding="utf-8") == "Πρωί\nένα απόγευμα δικό μου\n"


def _cut_off_turn(ledger: ChangeLedger, **files: str | None) -> None:
    """A turn that changes ``files`` and whose engine is ended before it is saved."""
    ledger.begin_turn(SESSION)
    session, turn = SimpleNamespace(change_ledger=ledger, session_id=SESSION), TurnFiles()
    touched = stdio_bridge._TurnTouchedPathSet(
        on_touched=lambda paths: stdio_bridge._note_touched_files(session, turn, paths)
    )
    for name, content in files.items():
        path = ledger.workspace_root / f"{name}.md"
        if content is None:
            path.unlink()
        else:
            path.write_text(content, encoding="utf-8")
        touched.update({path.name})


@pytest.mark.parametrize("retried", ["μισό\n", "ολόκληρο κείμενο\n"])
@pytest.mark.parametrize("earlier_turn", [False, True])
def test_undo_after_a_retry_takes_back_what_the_cut_off_turn_wrote(
    tmp_path: Path, retried: str, earlier_turn: bool
) -> None:
    workspace = _workspace(tmp_path, notes="πρώτο\n", old="παλιό\n")
    ledger = _ledger(workspace)
    if earlier_turn:
        _first_turn(ledger)
        (workspace / "notes.md").write_text("πρώτο\nδικό μου\n", encoding="utf-8")
    before = (workspace / "notes.md").read_text(encoding="utf-8")
    _cut_off_turn(ledger, notes="μισό\n", made="μισό\n", old=None)

    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    for name in ("notes", "made", "old"):
        (workspace / f"{name}.md").write_text(retried, encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="again", paths=("notes.md", "made.md", "old.md"))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == before
    assert (workspace / "old.md").read_text(encoding="utf-8") == "παλιό\n"
    assert not (workspace / "made.md").exists()


def test_a_cut_off_turns_files_are_known_by_another_spelling_of_their_names(
    tmp_path: Path,
) -> None:
    """A Mac finds a file by both Unicode forms of its name: the agent gives the one it read in a
    listing, and Git lists the other."""
    workspace = _workspace(tmp_path)
    given, listed = zip(
        *(
            (unicodedata.normalize("NFD", name), unicodedata.normalize("NFC", name))
            for name in ("Résumé.md", "παλιό.md")
        ),
        strict=True,
    )
    for one, other in zip(given, listed, strict=True):
        (workspace / one).write_text("before\n", encoding="utf-8")
        if not (workspace / other).exists():  # On other disks, a second name of the same file.
            os.link(workspace / one, workspace / other)
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    (workspace / given[0]).write_text("half\n", encoding="utf-8")
    for name in (given[1], listed[1]):
        (workspace / name).unlink(missing_ok=True)
    ledger.note_touched(SESSION, given)

    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    for name in listed:
        (workspace / name).write_text("whole\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="again", paths=listed)
    ledger.revert(SESSION, turn.checkpoint_id)

    for name in listed:
        assert (workspace / name).read_text(encoding="utf-8") == "before\n"


def test_a_drive_that_numbers_no_files_keeps_what_the_person_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some shared folders and network drives give every file the number 0."""
    looked_at = os.lstat

    def lstat(path, **options):
        found = looked_at(path, **options)
        # Windows adds what kind of link a file is, and a copy has to say it too.
        extra = (
            "st_atime_ns",
            "st_mtime_ns",
            "st_ctime_ns",
            "st_file_attributes",
            "st_reparse_tag",
        )
        rest = {name: getattr(found, name) for name in extra if hasattr(found, name)}
        return os.stat_result((found[0], 0, *found[2:10]), rest)

    workspace = _workspace(tmp_path, notes="one\n", page="title\n")
    monkeypatch.setattr("alysis_code.ide.change_ledger.os.lstat", lstat)
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("half\n", encoding="utf-8")
    ledger.note_touched(SESSION, ["notes.md"])
    (workspace / "page.md").write_text("the person's own title\n", encoding="utf-8")

    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    for name in ("notes.md", "page.md"):
        with (workspace / name).open("a", encoding="utf-8") as file:
            file.write("the turn's line\n")
    turn = ledger.capture(SESSION, turn_id="again", paths=["notes.md", "page.md"])
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "one\n"
    page = (workspace / "page.md").read_text(encoding="utf-8")
    assert page == "the person's own title\n"


def test_what_the_person_wrote_after_a_cut_off_turn_stays_theirs(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="one\n", page="title\n")
    ledger = _ledger(workspace)
    _cut_off_turn(ledger, notes="half\n")
    (workspace / "notes.md").write_text("half\nand mine\n", encoding="utf-8")
    (workspace / "page.md").write_text("my title\n", encoding="utf-8")

    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    for name in ("notes", "page"):
        (workspace / f"{name}.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="again", paths=("notes.md", "page.md"))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "half\nand mine\n"
    assert (workspace / "page.md").read_text(encoding="utf-8") == "my title\n"


def test_a_folder_a_cut_off_turn_deleted_comes_back_with_the_undo(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="one\n")
    (workspace / "drafts").mkdir()
    (workspace / "drafts" / "a.md").write_text("draft\n", encoding="utf-8")
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    shutil.rmtree(workspace / "drafts")
    ledger.note_touched(SESSION, ["drafts"])

    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("two\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="again", paths=("notes.md", "drafts"))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "drafts" / "a.md").read_text(encoding="utf-8") == "draft\n"
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "one\n"


@pytest.mark.parametrize("left", [b"", b"null", b'{"head": 1}', b'{"head": "x", "tr'])
def test_a_damaged_note_of_an_unsaved_turn_never_stops_the_next(
    tmp_path: Path, left: bytes
) -> None:
    workspace = _workspace(tmp_path, notes="one\n")
    _cut_off_turn(_ledger(workspace), notes="half\n")
    ledger = _ledger(workspace)
    ledger._open_turn_path(SESSION).write_bytes(left)

    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("whole\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="again", paths=("notes.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "half\n"


def test_a_note_that_cannot_be_written_costs_the_turn_nothing(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="one\n")
    ledger = _ledger(workspace)
    (ledger.storage_dir / "open-turns").write_text("in the way", encoding="utf-8")

    _cut_off_turn(ledger, notes="two\n")
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("notes.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "one\n"


@pytest.mark.parametrize("name", ["σ" * 200, "x" * 300, "a\0b"], ids=["greek", "long", "nul"])
def test_a_file_name_that_cannot_be_never_ends_the_turn(tmp_path: Path, name: str) -> None:
    ledger = _ledger(_workspace(tmp_path, notes="one\n"))
    ledger.begin_turn(SESSION)
    # A write that was refused is among the turn's paths too.
    ledger.note_touched(SESSION, [f"{name}.md", "notes.md"])

    assert "notes.md" in ledger._open_turns[SESSION].touched


@pytest.mark.parametrize("name", ["σ" * 200, "x" * 300, "a\0b"], ids=["greek", "long", "nul"])
def test_a_refused_file_name_leaves_the_rest_of_the_turn_undoable(
    tmp_path: Path, name: str
) -> None:
    workspace = _workspace(tmp_path, notes="one\n")
    ledger, turn = _ledger(workspace), TurnFiles()
    ledger.begin_turn(SESSION)
    ledger.save_outside_changes(SESSION, turn, paths=[f"{name}.md"])
    ledger.note_left(SESSION, turn, [f"{name}.md"])
    ledger.save_outside_changes(SESSION, turn, paths=["notes.md"])
    (workspace / "notes.md").write_text("two\n", encoding="utf-8")
    ledger.note_left(SESSION, turn, ["notes.md"])
    saved = ledger.capture_turn(SESSION, turn, turn_id="turn")

    assert saved is not None and [record.path for record in saved.changes] == ["notes.md"]
    ledger.revert(SESSION, saved.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "one\n"


@pytest.mark.parametrize("looks_first", [True, False])
def test_an_undo_takes_back_a_cut_off_reply_and_keeps_what_the_person_did_since(
    tmp_path: Path, looks_first: bool
) -> None:
    workspace = _workspace(tmp_path, notes="πρώτο\n", mine="παλιό\n", old="old\n")
    _cut_off_turn(_ledger(workspace), notes="μισό\n", made="μισό\n", old=None)
    (workspace / "mine.md").write_text("δικό μου\n", encoding="utf-8")

    ledger, turn = _ledger(workspace), TurnFiles()
    ledger.begin_turn(SESSION)
    if looks_first:
        ledger.save_outside_changes(SESSION, turn)
    ledger.save_outside_changes(SESSION, turn, paths=["notes.md"])
    (workspace / "notes.md").write_text("όλο\n", encoding="utf-8")
    ledger.note_left(SESSION, turn, ["notes.md"])
    (workspace / "mine.md").write_text("δικό μου, ξανά\n", encoding="utf-8")
    ledger.save_outside_changes(SESSION, turn)
    saved = ledger.capture_turn(SESSION, turn, turn_id="again")
    assert saved is not None
    ledger.revert(SESSION, saved.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "πρώτο\n"
    assert (workspace / "old.md").read_text(encoding="utf-8") == "old\n"
    assert not (workspace / "made.md").exists()
    assert (workspace / "mine.md").read_text(encoding="utf-8") == "δικό μου, ξανά\n"
    assert not any(ledger.files_left_out(saved))


def test_undo_in_one_chat_keeps_what_another_chat_did_before(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, page="title\n")
    page = workspace / "page.md"
    ledger = _ledger(workspace)
    _first_turn(ledger, "chat-b")

    ledger.begin_turn("chat-a")
    page.write_text("title\na section from chat A\n", encoding="utf-8")
    ledger.capture("chat-a", turn_id="a-1", paths=("page.md",))

    ledger.begin_turn("chat-b")
    page.write_text("Title\na section from chat A\n", encoding="utf-8")
    turn = ledger.capture("chat-b", turn_id="b-2", paths=("page.md",))
    ledger.revert("chat-b", turn.checkpoint_id)

    assert page.read_text(encoding="utf-8") == "title\na section from chat A\n"


def test_undo_gives_back_a_file_the_person_made_and_not_one_they_deleted(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, old="old\n")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    (workspace / "new.md").write_text("made by the person\n", encoding="utf-8")
    (workspace / "old.md").unlink()
    ledger.begin_turn(SESSION)
    (workspace / "new.md").write_text("made by the person, edited\n", encoding="utf-8")
    (workspace / "old.md").write_text("made again by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("new.md", "old.md"))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "new.md").read_text(encoding="utf-8") == "made by the person\n"
    assert not (workspace / "old.md").exists()


def test_a_file_the_turn_deleted_is_not_counted_as_left_out(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").unlink()
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("notes.md",))

    assert [(record.status, record.path) for record in turn.changes] == [("D", "notes.md")]
    assert turn.omitted_paths == ()
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


def test_a_turn_that_changes_nothing_leaves_the_last_undo_as_it_was(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    first = _first_turn(ledger)

    (workspace / "notes.md").write_text("notes of my own\n", encoding="utf-8")
    ledger.begin_turn(SESSION)

    newest = ledger.list(SESSION, limit=1)[0]
    assert newest.checkpoint_id == first
    ledger.revert(SESSION, first)
    assert not (workspace / f"aside-{SESSION}.md").exists()
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes of my own\n"


def test_what_the_person_changed_is_never_listed_as_something_to_undo(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="notes\n", other="other\n")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    (workspace / "other.md").write_text("mine\n", encoding="utf-8")
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))

    listed = ledger.list(SESSION)
    assert [item.kind for item in listed] == ["turn", "turn", "baseline"]
    assert [record.path for record in listed[0].changes] == ["notes.md"]
    diff = ledger.diff(SESSION, turn.checkpoint_id)["diff"]
    assert "by the model" in diff
    assert "mine" not in diff


def test_a_capture_that_failed_is_tried_again_from_the_same_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    notes = workspace / "notes.md"
    ledger = _ledger(workspace)
    _first_turn(ledger)
    notes.write_text("notes of my own\n", encoding="utf-8")
    ledger.begin_turn(SESSION)
    notes.write_text("Notes of my own\n", encoding="utf-8")

    def interrupted(**_kwargs: object) -> None:
        raise StaleWorkspaceError("Workspace files changed while it was captured.")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_stage_workspace", interrupted)
        with pytest.raises(StaleWorkspaceError):
            ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert notes.read_text(encoding="utf-8") == "notes of my own\n"


def test_a_crash_while_a_turn_is_saved_recovers_both_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    notes = workspace / "notes.md"
    ledger = _ledger(workspace)
    _first_turn(ledger)
    notes.write_text("notes of my own\n", encoding="utf-8")
    ledger.begin_turn(SESSION)
    notes.write_text("Notes of my own\n", encoding="utf-8")

    original_git = ledger._git

    def git_then_crash(args: list[str], **kwargs: object) -> object:
        result = original_git(args, **kwargs)
        if args[0] == "update-ref":
            raise sqlite3.OperationalError("the process ended here")
        return result

    monkeypatch.setattr(ledger, "_git", git_then_crash)
    with pytest.raises(ChangeLedgerError):
        ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))

    restarted = _ledger(workspace)
    newest = restarted.list(SESSION, limit=1)[0]
    assert newest.kind == "turn"
    assert newest.turn_id == "turn-2"
    restarted.revert(SESSION, newest.checkpoint_id)
    assert notes.read_text(encoding="utf-8") == "notes of my own\n"


def test_a_file_that_outgrew_the_limit_is_never_restored_to_an_older_copy(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, data="small\n", notes="notes\n")
    data = workspace / "data.md"
    ledger = _ledger(workspace, max_file_bytes=64, max_snapshot_bytes=4096)
    _first_turn(ledger)

    data.write_text("x" * 100, encoding="utf-8")
    ledger.begin_turn(SESSION)
    data.write_text("cut by the model\n", encoding="utf-8")
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("data.md", "notes.md"))

    assert [record.path for record in turn.changes] == ["notes.md"]
    assert "data.md" in turn.non_revertible_paths
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"
    assert data.read_text(encoding="utf-8") == "cut by the model\n"


@pytest.mark.parametrize("from_the_start", [True, False])
def test_a_file_that_is_being_written_does_not_cost_the_turn_its_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_the_start: bool
) -> None:
    workspace = _workspace(tmp_path, log="1\n", notes="notes\n")
    log = workspace / "log.md"
    ledger = _ledger(workspace)
    if not from_the_start:
        _first_turn(ledger)
    log.write_text("1\n2\n", encoding="utf-8")
    original_git = ledger._git

    def git_while_logging(args: list[str], **kwargs: object) -> object:
        result = original_git(args, **kwargs)
        if args[0] == "add":
            log.write_text(log.read_text(encoding="utf-8") + "more\n", encoding="utf-8")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_git", git_while_logging)
        ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))

    assert "log.md" in turn.non_revertible_paths
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


@pytest.mark.parametrize("from_the_start", [True, False])
def test_a_new_repository_inside_the_project_does_not_stop_a_turn(
    tmp_path: Path, from_the_start: bool
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)

    def make_repository() -> None:
        subprocess.run(["git", "init", "-q", os.fspath(workspace / "inner")], check=True)
        (workspace / "inner" / "file.txt").write_text("inner\n", encoding="utf-8")

    if from_the_start:
        make_repository()
    _first_turn(ledger)
    if not from_the_start:
        make_repository()
    (workspace / "notes.md").write_text("notes of my own\n", encoding="utf-8")
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes of my own\n"
    assert (workspace / "inner" / "file.txt").read_text(encoding="utf-8") == "inner\n"


def test_a_file_that_became_a_folder_is_followed(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    (workspace / "notes.md").unlink()
    (workspace / "notes.md").mkdir()
    inside = workspace / "notes.md" / "part.md"
    inside.write_text("mine\n", encoding="utf-8")
    ledger.begin_turn(SESSION)
    inside.write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md/part.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert inside.read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("name", ["[id].tsx", "a*.md", ":notes.md"])
@pytest.mark.skipif(os.name == "nt", reason="Windows allows no such names, apart from brackets")
def test_a_name_that_looks_like_a_pattern_means_only_that_file(tmp_path: Path, name: str) -> None:
    workspace = _workspace(tmp_path)
    (workspace / name).write_text("before\n", encoding="utf-8")
    neighbours = [workspace / other for other in ("i.tsx", "ab.md", "notes.md")]
    for neighbour in neighbours:
        neighbour.write_text("before\n", encoding="utf-8")
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    for path in (workspace / name, *neighbours):
        path.write_text("after\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=(name,))

    assert [record.path for record in turn.changes] == [name]
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / name).read_text(encoding="utf-8") == "before\n"
    assert {neighbour.read_text(encoding="utf-8") for neighbour in neighbours} == {"after\n"}


@pytest.mark.parametrize(
    ("rule", "content"),
    [
        ("* text=auto\n", b"one\r\ntwo\r\n"),
        ("*.txt text eol=crlf\n", b"one\r\ntwo\r\n"),
        ("*.txt ident\n", b"$Id: 1234 $\n"),
        ("*.txt working-tree-encoding=UTF-16LE\n", "δύο\n".encode("utf-16-le")),
    ],
)
def test_undo_gives_back_the_exact_bytes_under_the_projects_own_rules(
    tmp_path: Path, rule: str, content: bytes
) -> None:
    workspace = _workspace(tmp_path)
    (workspace / ".gitattributes").write_text(rule, encoding="utf-8")
    target = workspace / "text.txt"
    target.write_bytes(content)
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    target.write_bytes(content + content)
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("text.txt",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert target.read_bytes() == content


def test_a_chat_from_before_exact_bytes_gets_them_with_its_next_turn(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace / ".gitattributes").write_text("* text=auto\n", encoding="utf-8")
    target = workspace / "text.txt"
    target.write_bytes(b"one\r\ntwo\r\n")
    ledger = _ledger(workspace)
    # The store as earlier versions left it: a converted copy that its index calls unchanged.
    (ledger.git_dir / "info" / "attributes").unlink()
    with sqlite3.connect(ledger.database_path) as db:
        db.execute("DELETE FROM ledger_schema WHERE key = 'exact_bytes_version'")
    ledger.ensure_baseline(SESSION)

    restarted = _ledger(workspace)
    restarted.begin_turn(SESSION)
    target.write_bytes(b"one\r\nTWO\r\n")
    turn = restarted.capture(SESSION, turn_id="turn-2", paths=("text.txt",))
    restarted.revert(SESSION, turn.checkpoint_id)

    assert target.read_bytes() == b"one\r\ntwo\r\n"


def test_storage_that_fails_before_a_turn_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    _first_turn(ledger)
    original_git = ledger._git

    def broken(args: list[str], **kwargs: object) -> object:
        if args[0] == "status":
            raise ChangeLedgerError("Checkpoint Git operation failed.")
        return original_git(args, **kwargs)

    monkeypatch.setattr(ledger, "_git", broken)
    with pytest.raises(ChangeLedgerError):
        ledger.begin_turn(SESSION)


def test_a_folder_the_person_replaced_with_a_link_leaves_undo_working(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    folder = workspace / "pages"
    folder.mkdir()
    (folder / "one.md").write_text("one\n", encoding="utf-8")
    (folder / "two.md").write_text("two\n", encoding="utf-8")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    moved = tmp_path / "elsewhere"
    folder.rename(moved)
    (moved / "two.md").write_text("two, edited\n", encoding="utf-8")
    try:
        folder.symlink_to(moved, target_is_directory=True)
    except OSError:
        pytest.skip("This computer does not allow links.")
    for number, text in ((2, "by the model\n"), (3, "by the model, again\n")):
        ledger.begin_turn(SESSION)
        (workspace / "notes.md").write_text(text, encoding="utf-8")
        turn = ledger.capture(SESSION, turn_id=f"turn-{number}", paths=("notes.md",))
        assert [record.path for record in turn.changes] == ["notes.md"]
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "by the model\n"
    assert folder.is_symlink()
    assert (moved / "one.md").read_text(encoding="utf-8") == "one\n"
    assert (moved / "two.md").read_text(encoding="utf-8") == "two, edited\n"


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has junctions")
@pytest.mark.parametrize("place", ["from the start", "added later", "in place of a folder"])
def test_a_junction_out_of_the_project_leaves_undo_working(tmp_path: Path, place: str) -> None:
    import _winapi

    workspace = _workspace(tmp_path, notes="notes\n")
    junction = workspace / "pages"
    outside = tmp_path / "elsewhere"
    if place == "in place of a folder":
        junction.mkdir()
        (junction / "one.md").write_text("one\n", encoding="utf-8")
        (junction / "two.md").write_text("two\n", encoding="utf-8")
    else:
        outside.mkdir()
        (outside / "one.md").write_text("one\n", encoding="utf-8")
    if place == "from the start":
        _winapi.CreateJunction(os.fspath(outside), os.fspath(junction))
    ledger = _ledger(workspace)
    _first_turn(ledger)
    if place == "in place of a folder":
        junction.rename(outside)
    if place != "from the start":
        _winapi.CreateJunction(os.fspath(outside), os.fspath(junction))
    (outside / "two.md").write_text("two, edited\n", encoding="utf-8")

    for number, text in ((2, "by the model\n"), (3, "by the model, again\n")):
        ledger.begin_turn(SESSION)
        (workspace / "notes.md").write_text(text, encoding="utf-8")
        turn = ledger.capture(SESSION, turn_id=f"turn-{number}", paths=("notes.md",))
        assert [record.path for record in turn.changes] == ["notes.md"]
        assert "pages/" in turn.non_revertible_paths
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "by the model\n"
    assert junction.is_junction()
    assert (outside / "one.md").read_text(encoding="utf-8") == "one\n"
    assert (outside / "two.md").read_text(encoding="utf-8") == "two, edited\n"


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has junctions")
def test_a_junction_inside_the_project_is_a_folder_of_it(tmp_path: Path) -> None:
    import _winapi

    workspace = _workspace(tmp_path)
    (workspace / "library").mkdir()
    shared = workspace / "library" / "shared.md"
    shared.write_text("shared\n", encoding="utf-8")
    _winapi.CreateJunction(os.fspath(workspace / "library"), os.fspath(workspace / "linked"))
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    shared.write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("linked/shared.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert shared.read_text(encoding="utf-8") == "shared\n"


@pytest.mark.skipif(os.name != "nt", reason="Only Windows lets a program keep a file to itself")
@pytest.mark.parametrize("from_the_start", [True, False])
def test_a_file_another_program_keeps_to_itself_leaves_undo_working(
    tmp_path: Path, from_the_start: bool
) -> None:
    import _winapi

    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    if not from_the_start:
        _first_turn(ledger)
    # As Word and Excel do beside every document they have open.
    owner = workspace / "~$notes.docx"
    owner.write_bytes(b"open")
    read_write, share_nothing, open_existing = 0xC0000000, 0, 3
    handle = _winapi.CreateFile(os.fspath(owner), read_write, share_nothing, 0, open_existing, 0, 0)
    try:
        ledger.begin_turn(SESSION)
        (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
        turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))
        ledger.revert(SESSION, turn.checkpoint_id)
    finally:
        _winapi.CloseHandle(handle)

    assert owner.name in turn.non_revertible_paths
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


def _junction(folder: Path, target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Windows junction, or elsewhere a link that Python and Git see as they see a junction.

    It is a folder and no symbolic link to both, and Git lists the files behind it.
    """

    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(folder))
        return
    folder.symlink_to(target, target_is_directory=True)
    is_symlink, islink, git = Path.is_symlink, os.path.islink, ChangeLedger._git
    monkeypatch.setattr(Path, "is_symlink", lambda path: path != folder and is_symlink(path))
    monkeypatch.setattr(os.path, "islink", lambda path: Path(path) != folder and islink(path))
    monkeypatch.setattr(os.path, "isjunction", lambda path: Path(path) == folder)

    def lists(ledger: ChangeLedger, args: list[str], **options: object):
        result = git(ledger, args, **options)
        if args[0] in ("ls-files", "status"):
            mark = b"?? " if args[0] == "status" else b""
            link = folder.name.encode()
            behind = b"".join(
                mark + link + b"/" + item.name.encode() + b"\0" for item in sorted(target.iterdir())
            )
            result.stdout = result.stdout.replace(mark + link + b"\0", behind)
        return result

    monkeypatch.setattr(ChangeLedger, "_git", lists)


@pytest.mark.parametrize("from_the_start", [True, False])
def test_a_junction_to_another_place_leaves_undo_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_the_start: bool
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    folder, moved = workspace / "pages", tmp_path / "elsewhere"
    made = moved if from_the_start else folder
    made.mkdir()
    (made / "one.md").write_text("one\n", encoding="utf-8")
    (made / "two.md").write_text("two\n", encoding="utf-8")
    ledger = _ledger(workspace)
    if from_the_start:
        _junction(folder, moved, monkeypatch)
        _first_turn(ledger)
    else:
        _first_turn(ledger)
        folder.rename(moved)
        _junction(folder, moved, monkeypatch)

    for number, text in ((2, "by the model\n"), (3, "by the model, again\n")):
        ledger.begin_turn(SESSION)
        (workspace / "notes.md").write_text(text, encoding="utf-8")
        turn = ledger.capture(SESSION, turn_id=f"turn-{number}", paths=("notes.md",))
        assert [record.path for record in turn.changes] == ["notes.md"]
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "by the model\n"
    assert os.path.isjunction(folder)
    assert {item.name for item in moved.iterdir()} == {"one.md", "two.md"}


def test_a_file_that_goes_away_while_the_start_is_saved_is_only_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    _first_turn(ledger)
    (workspace / "notes.md").write_text("notes of my own\n", encoding="utf-8")
    passing = workspace / "passing.tmp"
    passing.write_text("for a moment\n", encoding="utf-8")
    git = ledger._git

    def goes_away(args: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "add":
            passing.unlink(missing_ok=True)
        return git(args, **options)

    monkeypatch.setattr(ledger, "_git", goes_away)
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes of my own\n"


def test_a_lock_left_by_a_stopped_git_does_not_end_undo(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    first = _first_turn(ledger)
    (index,) = ledger.index_dir.glob("*.index")
    index.with_name(f"{index.name}.lock").touch()

    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))

    assert turn.checkpoint_id != first
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


def test_a_ledger_another_window_holds_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    _first_turn(ledger)
    monkeypatch.setattr(change_ledger, "_BUSY_TIMEOUT_SECONDS", 0.05)
    other = sqlite3.connect(ledger.database_path)
    try:
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(ChangeLedgerError, match="busy"):
            ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md",))
    finally:
        other.close()
    ledger.begin_turn(SESSION)


@pytest.mark.parametrize(
    ("before", "changed", "named"),
    [
        ("README.md", "README.md", "readme.md"),
        ("Src/App.tsx", "Src/App.tsx", "src/app.tsx"),
        ("Έργα/Αρχείο.txt", "Έργα/Αρχείο.txt", "έργα/αρχείο.txt"),
        ("Src/App.tsx", "Src/New.tsx", "src/New.tsx"),
        ("Src/App.tsx", None, "src/app.tsx"),
    ],
)
def test_a_file_named_in_other_capitals_can_be_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str, changed: str | None, named: str
) -> None:
    if os.name != "nt":
        # Stands in for a disk that takes both names for the one file.
        monkeypatch.setattr(change_ledger, "_disk_ignores_capitals", lambda _folder: True)
    workspace = _workspace(tmp_path, other="mine\n")
    (workspace / before).parent.mkdir(exist_ok=True)
    (workspace / before).write_text("one\n", encoding="utf-8")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    ledger.begin_turn(SESSION)
    (workspace / "other.md").write_text("mine, later\n", encoding="utf-8")
    if changed is None:
        (workspace / before).unlink()
    else:
        (workspace / changed).write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=(named,))

    assert [record.path for record in turn.changes] == [changed or before]
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / before).read_text(encoding="utf-8") == "one\n"
    assert changed in (None, before) or not (workspace / changed).exists()
    assert (workspace / "other.md").read_text(encoding="utf-8") == "mine, later\n"


def test_a_disk_that_minds_capitals_has_two_files(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path, README="mine\n")
    if (workspace / "readme.md").exists():
        pytest.skip("this disk ignores capitals")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    ledger.begin_turn(SESSION)
    (workspace / "README.md").write_text("mine, later\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("readme.md",))

    assert turn.changes == ()


def test_undo_removes_a_file_that_is_marked_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        remove = Path.unlink

        def as_on_windows(path: Path, missing_ok: bool = False) -> None:
            if os.path.lexists(path) and not path.lstat().st_mode & stat.S_IWRITE:
                raise PermissionError(13, "Access is denied", os.fspath(path))
            remove(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", as_on_windows)
    workspace = _workspace(tmp_path, notes="one\n")
    notes, copied = workspace / "notes.md", workspace / "copied.md"
    ledger = _ledger(workspace)
    _first_turn(ledger)

    ledger.begin_turn(SESSION)
    notes.write_text("by the model\n", encoding="utf-8")
    copied.write_text("by the model\n", encoding="utf-8")
    for path in (notes, copied):
        path.chmod(stat.S_IREAD)
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md", "copied.md"))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert notes.read_text(encoding="utf-8") == "one\n"
    assert sorted(path.name for path in workspace.iterdir()) == [f"aside-{SESSION}.md", "notes.md"]


@pytest.mark.parametrize("touched", ["shared", "shared/one.md"])
def test_undoing_a_turn_that_made_a_junction_keeps_the_files_behind_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, touched: str
) -> None:
    # As "npm install" does on Windows for the packages of a workspace.
    workspace = _workspace(tmp_path, notes="notes\n")
    package = workspace / "packages"
    package.mkdir()
    (package / "one.md").write_text("mine\n", encoding="utf-8")
    ledger = _ledger(workspace)
    _first_turn(ledger)

    ledger.begin_turn(SESSION)
    _junction(workspace / "shared", package, monkeypatch)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("notes.md", touched))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (package / "one.md").read_text(encoding="utf-8") == "mine\n"
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


def test_a_file_changed_through_a_junction_inside_the_project_can_be_undone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    package = workspace / "packages"
    package.mkdir()
    shared = package / "one.md"
    shared.write_text("mine\n", encoding="utf-8")
    _junction(workspace / "shared", package, monkeypatch)
    ledger = _ledger(workspace)

    ledger.begin_turn(SESSION)
    shared.write_text("by the model\n", encoding="utf-8")
    # One tool named it through the junction, another by its own place.
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("shared/one.md", "packages/one.md"))

    assert [record.path for record in turn.changes] == ["packages/one.md"]
    ledger.revert(SESSION, turn.checkpoint_id)
    assert shared.read_text(encoding="utf-8") == "mine\n"


def test_an_older_restore_point_never_deletes_through_a_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    package = workspace / "packages"
    package.mkdir()
    (package / "one.md").write_text("mine\n", encoding="utf-8")
    ledger = _ledger(workspace)
    _first_turn(ledger)
    ledger.begin_turn(SESSION)
    (workspace / "shared").mkdir()
    (workspace / "shared" / "one.md").write_text("mine\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-2", paths=("shared/one.md",))
    # Before, the files behind a junction were recorded just as if this were one.
    shutil.rmtree(workspace / "shared")
    _junction(workspace / "shared", package, monkeypatch)

    with pytest.raises(StaleWorkspaceError):
        ledger.revert(SESSION, turn.checkpoint_id)

    assert (package / "one.md").read_text(encoding="utf-8") == "mine\n"


def test_undo_after_a_retry_knows_a_file_the_cut_off_turn_named_in_other_capitals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        monkeypatch.setattr(change_ledger, "_disk_ignores_capitals", lambda _folder: True)
    workspace = _workspace(tmp_path, README="one\n")
    page = workspace / "README.md"
    if not (workspace / "readme.md").exists():  # On other disks, a second name of the same file.
        os.link(page, workspace / "readme.md")
    ledger = _ledger(workspace)
    _first_turn(ledger)
    ledger.begin_turn(SESSION)
    page.write_text("half of it\n", encoding="utf-8")
    ledger.note_touched(SESSION, ["readme.md"])

    retried = _ledger(workspace)
    retried.begin_turn(SESSION)
    page.write_text("half of it, and the rest\n", encoding="utf-8")
    turn = retried.capture(SESSION, turn_id="turn-2", paths=("README.md",))
    retried.revert(SESSION, turn.checkpoint_id)

    assert page.read_text(encoding="utf-8") == "one\n"


def _large_workspace(tmp_path: Path) -> Path:
    workspace = _workspace(tmp_path, notes="notes\n")
    for number in range(300):
        folder = workspace / f"part-{number % 7}"
        folder.mkdir(exist_ok=True)
        (folder / f"{number}.md").write_text(f"{number}\n", encoding="utf-8")
    long_ago = 1_600_000_000
    for path in workspace.rglob("*.md"):
        os.utime(path, (long_ago, long_ago))
    return workspace


def test_a_large_project_is_saved_with_few_git_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _large_workspace(tmp_path)
    ledger = _ledger(workspace)
    commands: list[str] = []
    git = ledger._git

    def counted(args: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(args[0])
        return git(args, **options)

    monkeypatch.setattr(ledger, "_git", counted)
    ledger.begin_turn(SESSION)
    saves = [name for name in commands if name in ("add", "update-index", "-c")]
    assert len(saves) == 1
    for name in ("part-3/3.md", "notes.md"):
        (workspace / name).write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("part-3/3.md", "notes.md"))
    ledger.revert(SESSION, turn.checkpoint_id)

    assert (workspace / "part-3/3.md").read_text(encoding="utf-8") == "3\n"
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


@pytest.mark.parametrize("meanwhile", ["changed", "gone"])
def test_one_restless_file_in_a_large_project_costs_only_its_own_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meanwhile: str
) -> None:
    workspace = _large_workspace(tmp_path)
    ledger = _ledger(workspace)
    restless = workspace / "part-0" / "7.md"
    git = ledger._git

    def while_saving(args: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        if meanwhile == "gone":
            if "--stdin" in args:
                restless.unlink(missing_ok=True)
            return git(args, **options)
        result = git(args, **options)
        if "--stdin" in args:
            restless.write_text("8\n", encoding="utf-8")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_git", while_saving)
        ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("notes.md",))

    assert turn.non_revertible_paths == ("part-0/7.md",)
    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"


def test_a_full_disk_ends_the_first_restore_point_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = _ledger(_large_workspace(tmp_path))
    git = ledger._git
    saves = []

    def full(args: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "add" or "--stdin" in args:
            saves.append(args)
            return subprocess.CompletedProcess(args, 128, b"", b"No space left on device")
        return git(args, **options)

    monkeypatch.setattr(ledger, "_git", full)
    with pytest.raises(ChangeLedgerError):
        ledger.begin_turn(SESSION)

    assert len(saves) < 150


@pytest.mark.parametrize("for_a_moment", [True, False])
def test_a_moved_aside_copy_another_program_holds_does_not_fail_the_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, for_a_moment: bool
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    (workspace / "notes.md").write_text("by the model\n", encoding="utf-8")
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("notes.md",))
    remove = Path.unlink
    looks: list[Path] = []

    def held(path: Path, missing_ok: bool = False) -> None:
        if path.name.endswith(".displaced") and not (for_a_moment and looks):
            looks.append(path)
            raise PermissionError(13, "The file is used by another process", os.fspath(path))
        remove(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", held)
        assert ledger.revert(SESSION, turn.checkpoint_id).kind == "revert"

    assert (workspace / "notes.md").read_text(encoding="utf-8") == "notes\n"
    assert looks
    if for_a_moment:  # A virus scanner looks at the file and lets go.
        assert [path.name for path in workspace.iterdir()] == ["notes.md"]
    ledger.begin_turn(SESSION)


@pytest.mark.parametrize("empty_file_is", ["what the undo left", "the person's"])
def test_after_a_cut_off_undo_only_its_own_empty_file_goes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_file_is: str
) -> None:
    workspace = _workspace(tmp_path, page="before\n")
    page = workspace / "page.md"
    ledger = _ledger(workspace)
    ledger.begin_turn(SESSION)
    page.unlink()
    turn = ledger.capture(SESSION, turn_id="turn-1", paths=("page.md",))

    class Ended(BaseException):
        pass

    def ends(*_args: object, **_options: object) -> None:
        raise Ended

    unfinished = workspace / ".page.md.abcd_123.staged"
    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_restore_paths", ends)
        with pytest.raises(Ended):
            ledger.revert(SESSION, turn.checkpoint_id)
    page.touch()
    if empty_file_is == "what the undo left":
        unfinished.write_text("before\n", encoding="utf-8")

    _ledger(workspace)

    assert page.exists() == (empty_file_is == "the person's")
    assert not unfinished.exists()


def test_thousands_of_new_files_leave_undo_working_for_later_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path, notes="notes\n")
    monkeypatch.setattr(change_ledger, "_MAX_OMITTED_PATHS", 50)
    ledger = _ledger(workspace, max_file_bytes=64, max_snapshot_bytes=1024)
    _first_turn(ledger)
    photos = workspace / "photos"
    photos.mkdir()
    for index in range(200):
        (photos / f"photo-{index:03}.md").write_text("x" * 64, encoding="utf-8")

    for number, text in ((2, "second\n"), (3, "third\n")):
        ledger.begin_turn(SESSION)
        (workspace / "notes.md").write_text(text, encoding="utf-8")
        turn = ledger.capture(SESSION, turn_id=f"turn-{number}", paths=("notes.md",))
        assert [record.path for record in turn.changes] == ["notes.md"]

    ledger.revert(SESSION, turn.checkpoint_id)
    assert (workspace / "notes.md").read_text(encoding="utf-8") == "second\n"
    assert len(list(photos.iterdir())) == 200
