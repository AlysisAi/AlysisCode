"""A chat's first restore point reads only the files that nobody knows, and is still exact."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code.ide import change_ledger, known_files
from alysis_code.ide.change_ledger import ChangeLedger
from alysis_code.patient_wait import stopping_with
from alysis_code.process_reaping import CommandCancelledError

LONG_AGO = time.time() - 86_400


@pytest.fixture(autouse=True)
def small_projects_count(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(change_ledger, "_WORTH_ASKING_ABOUT", 1)
    # The files of a test are always new. What "settled" guards against has a test of its own.
    monkeypatch.setattr(change_ledger, "_SETTLED_NS", 0)


def _git(root: Path, *args: str) -> str:
    settings = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
    done = subprocess.run(
        ["git", *settings, *args], cwd=root, check=True, capture_output=True, encoding="utf-8"
    )
    return done.stdout


def _write(root: Path, name: str, content: bytes) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (LONG_AGO, LONG_AGO))
    return path


def _repository(tmp_path: Path, files: dict[str, bytes], *settings: str) -> Path:
    root = tmp_path / "Projekt Ελλάδα"
    root.mkdir()
    _git(root, "init", "-q")
    for setting in settings:
        _git(root, "config", *setting.split("=", 1))
    for name, content in files.items():
        _write(root, name, content)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "all")
    return root


class _Reads:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.names: list[str] = []
        original = ChangeLedger._path_content

        def read(ledger: ChangeLedger, path: Path):
            self.names.append(path.relative_to(ledger.workspace_root).as_posix())
            return original(ledger, path)

        monkeypatch.setattr(ChangeLedger, "_path_content", read)

    def take(self) -> list[str]:
        names, self.names = sorted(self.names), []
        return names


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    return _Reads(monkeypatch)


def _saved(root: Path, storage: Path, session: str = "one") -> tuple[str, tuple[str, ...]]:
    ledger = ChangeLedger(root, storage_root=storage)
    checkpoint = ledger.ensure_baseline(session)
    return ledger._tree_oid(checkpoint), tuple(sorted(checkpoint.omitted_paths))


def _saved_by_reading(root: Path, storage: Path) -> tuple[str, tuple[str, ...]]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ChangeLedger, "_known_unchanged", lambda *_args, **_kwargs: {})
        return _saved(root, storage)


TEXTS = {
    "README.md": b"one\ntwo\n",
    "src/καλημέρα.txt": "γεια\nσου\n".encode(),
    "src/[a]*?.txt" if os.name != "nt" else "src/[a].txt": b"name\n",
    "empty": b"",
    "no end of line": b"last",
    "picture.bin": bytes(range(256)) * 40,
}


@pytest.mark.parametrize("settings", [(), ("core.autocrlf=true",), ("core.autocrlf=input",)])
def test_an_unchanged_repository_is_saved_without_reading_it(
    tmp_path: Path, reads: _Reads, settings: tuple[str, ...]
) -> None:
    root = _repository(
        tmp_path, {**TEXTS, "windows.txt": b"eins\r\nzwei\r\n", "lone.txt": b"a\rb\n"}, *settings
    )
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()

    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == []


def test_the_next_message_and_undo_work_on_what_was_not_read(tmp_path: Path, reads: _Reads) -> None:
    root = _repository(
        tmp_path, {**TEXTS, "windows.txt": b"eins\r\nzwei\r\n"}, "core.autocrlf=true"
    )
    ledger = ChangeLedger(root, storage_root=tmp_path / "store")
    ledger.ensure_baseline("one")
    ledger.begin_turn("one")
    assert reads.take() == []

    (root / "windows.txt").write_bytes(b"drei\r\n")
    (root / "README.md").unlink()
    turn = ledger.capture("one", turn_id="turn-1", paths=("windows.txt", "README.md"))
    # The project's own repository isn't needed any more.
    shutil.rmtree(root / ".git", onerror=_writable)
    ledger.revert("one", turn.checkpoint_id)

    assert (root / "windows.txt").read_bytes() == b"eins\r\nzwei\r\n"
    assert (root / "README.md").read_bytes() == TEXTS["README.md"]


def _writable(again, path, _error) -> None:
    os.chmod(path, 0o700)
    again(path)


def test_only_what_git_cannot_answer_for_is_read(tmp_path: Path, reads: _Reads) -> None:
    root = _repository(
        tmp_path,
        {
            **TEXTS,
            ".gitattributes": b"*.id ident\n*.u16 working-tree-encoding=UTF-16LE\n*.f filter=x\n",
            "mixed.txt": b"a\r\nb\nc\r\n",
            "stamp.id": b"$Id$\n",
            "wide.u16": "Übung\n".encode("utf-16-le"),
            "filtered.f": b"filtered\n",
            "assumed.txt": b"before\n",
            "skipped.txt": b"before\n",
            "same size.txt": b"before\n",
            "changed.txt": b"before\n",
            "gone.txt": b"before\n",
        },
        "core.autocrlf=true",
    )
    for name, flag in (("assumed.txt", "--assume-unchanged"), ("skipped.txt", "--skip-worktree")):
        _git(root, "update-index", flag, name)
        _write(root, name, b"AFTER!\n")  # The same size and time as before.
    (root / "same size.txt").write_bytes(b"AFTER!\n")
    _write(root, "changed.txt", b"longer than before\n")
    (root / "gone.txt").unlink()
    _write(root, "new.txt", b"new\n")
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()

    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == [
        "assumed.txt",
        "changed.txt",
        "filtered.f",
        "mixed.txt",
        "new.txt",
        "same size.txt",
        "skipped.txt",
        "stamp.id",
        "wide.u16",
    ]


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows gives a file that takes another's place the other's creation time, so nothing "
    "tells them apart. Git and every later message of a chat miss it there as well.",
)
def test_a_file_replaced_by_one_of_the_same_size_and_age_is_read(
    tmp_path: Path, reads: _Reads
) -> None:
    root = _repository(tmp_path, TEXTS)
    other = _write(root, "other", b"ONE\nTWO\n")
    os.replace(other, root / "README.md")

    tree = _saved(root, tmp_path / "known")
    assert reads.take() == ["README.md"]
    assert tree == _saved_by_reading(root, tmp_path / "read")


def test_a_file_changed_just_before_git_noted_it_is_read(tmp_path: Path, reads: _Reads) -> None:
    root = _repository(tmp_path, TEXTS)
    now = time.time_ns()
    os.utime(root / "README.md", ns=(now, now))
    _git(root, "add", "-A")
    _git(root, "update-index", "--refresh")
    # Git may take longer than "just before" to start.
    soon = (root / "README.md").stat().st_mtime_ns + known_files._FINE_STEP_NS // 2
    os.utime(root / ".git" / "index", ns=(soon, soon))

    _saved(root, tmp_path / "known")
    assert reads.take() == ["README.md"]


def test_secrets_and_ignored_files_that_git_tracks_are_treated_as_before(tmp_path: Path) -> None:
    root = _repository(tmp_path, {**TEXTS, "kept.log": b"kept\n", ".env": b"KEY=1\n"})
    _write(root, ".gitignore", b"*.log\n")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(change_ledger, "DEFAULT_MAX_FILE_BYTES", 1024, raising=False)
        expected = _saved_by_reading(root, tmp_path / "read")
        assert ".env" in expected[1]
        assert _saved(root, tmp_path / "known") == expected


@pytest.mark.parametrize(
    "limits", [{"max_file_bytes": 1000}, {"max_file_bytes": 11_000, "max_snapshot_bytes": 11_000}]
)
def test_the_size_limits_leave_out_the_same_files(tmp_path: Path, limits: dict[str, int]) -> None:
    root = _repository(tmp_path, {**TEXTS, "another picture.bin": bytes(range(256)) * 41})
    saved = []
    for name, known in (("read", False), ("known", True)):
        with pytest.MonkeyPatch.context() as patch:
            if not known:
                patch.setattr(ChangeLedger, "_known_unchanged", lambda *_a, **_k: {})
            ledger = ChangeLedger(root, storage_root=tmp_path / name, **limits)
            checkpoint = ledger.ensure_baseline("one")
            saved.append((ledger._tree_oid(checkpoint), sorted(checkpoint.omitted_paths)))
    assert saved[0] == saved[1]
    assert "picture.bin" in saved[0][1]


def test_a_folder_of_a_larger_repository(tmp_path: Path, reads: _Reads) -> None:
    root = _repository(tmp_path, {f"part/{name}": content for name, content in TEXTS.items()})
    expected = _saved_by_reading(root / "part", tmp_path / "read")
    reads.take()

    assert _saved(root / "part", tmp_path / "known") == expected
    assert reads.take() == []


def test_a_new_chat_knows_what_another_chat_of_the_project_read(
    tmp_path: Path, reads: _Reads
) -> None:
    root = tmp_path / "Ordner"
    for name, content in TEXTS.items():
        _write(root, name, content)
    storage = tmp_path / "store"
    first = _saved(root, storage)
    assert len(reads.take()) == len(TEXTS)
    # An index doesn't answer for files as young as itself.
    index = next(iter((ChangeLedger(root, storage_root=storage).index_dir).glob("*.index")))
    later = time.time() + 60
    os.utime(index, (later, later))
    _write(root, "README.md", b"changed since\n")

    second = _saved(root, storage, "two")
    assert reads.take() == ["README.md"]
    assert second != first
    assert second == _saved_by_reading(root, tmp_path / "read")


def test_a_content_that_is_lost_from_the_store_is_read_again(tmp_path: Path, reads: _Reads) -> None:
    root = tmp_path / "Ordner"
    for name, content in TEXTS.items():
        _write(root, name, content)
    storage = tmp_path / "store"
    expected = _saved(root, storage)
    ledger = ChangeLedger(root, storage_root=storage)
    oid = ledger._blob_oid(TEXTS["README.md"])
    lost = ledger.git_dir / "objects" / oid[:2] / oid[2:]
    lost.chmod(0o600)
    lost.unlink()
    reads.take()

    assert _saved(root, storage, "two") == expected
    assert reads.take() == ["README.md"]


def test_a_repository_that_lost_a_content_or_names_another_for_it(
    tmp_path: Path, reads: _Reads
) -> None:
    root = _repository(tmp_path, TEXTS)
    lost = _git(root, "rev-parse", "HEAD:README.md").strip()
    replaced = _git(root, "rev-parse", "HEAD:no end of line").strip()
    _git(root, "replace", replaced, _git(root, "rev-parse", "HEAD:empty").strip())
    path = root / ".git" / "objects" / lost[:2] / lost[2:]
    path.chmod(0o600)
    path.unlink()
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()

    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == ["README.md"]


def test_a_repository_that_cannot_be_read_costs_only_time(tmp_path: Path, reads: _Reads) -> None:
    root = _repository(tmp_path, TEXTS)
    (root / ".git" / "index").write_bytes(b"not an index")
    names = sorted(TEXTS)

    tree, _omitted = _saved(root, tmp_path / "known")
    assert reads.take() == names
    assert tree == _saved_by_reading(root, tmp_path / "read")[0]


@pytest.mark.parametrize("asked", ["_known_to_other_chats", "_known_to_the_repository"])
def test_a_stop_while_others_are_asked_ends_the_restore_point(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    root = _repository(tmp_path, TEXTS)
    if asked == "_known_to_other_chats":
        _saved(root, tmp_path / "known")
        reads.take()
    stopped = threading.Event()
    original = getattr(ChangeLedger, asked)

    def ask(ledger: ChangeLedger, *args):
        stopped.set()
        return original(ledger, *args)

    monkeypatch.setattr(ChangeLedger, asked, ask)
    with stopping_with(stopped.is_set), pytest.raises(CommandCancelledError):
        _saved(root, tmp_path / "known", session="two")
    assert stopped.is_set()
    assert reads.take() == []


def test_the_project_starts_no_program_of_its_own(tmp_path: Path) -> None:
    root = _repository(tmp_path, {**TEXTS, ".gitattributes": b"*.md filter=own\n"})
    trace = tmp_path / "started"
    program = f'"{sys.executable}" -c "open({str(trace.as_posix())!r}, {"w"!r})"'
    _git(root, "config", "filter.own.clean", program)
    _git(root, "config", "filter.own.smudge", program)
    _git(root, "config", "core.fsmonitor", program)

    _saved(root, tmp_path / "known")
    assert not trace.exists()


def test_files_that_nobody_knows_are_read_side_by_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Ordner"
    for number in range(16):
        _write(root, f"{number}.txt", str(number).encode())
    together = threading.Barrier(4)
    original = ChangeLedger._path_content

    def read(ledger: ChangeLedger, path: Path):
        together.wait(timeout=30)  # Breaks unless four files are open at once.
        return original(ledger, path)

    monkeypatch.setattr(ChangeLedger, "_path_content", read)
    _saved(root, tmp_path / "store")


def test_a_file_saved_twice_in_one_step_of_the_disks_time_is_not_taken_for_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Ordner"
    _write(root, "a.txt", b"first\n").touch()
    _write(root, "b.txt", b"other\n")
    later = 0
    clock = SimpleNamespace(**{**vars(time), "time_ns": lambda: time.time_ns() + later})
    monkeypatch.setattr(change_ledger, "time", clock)
    monkeypatch.setattr(change_ledger, "_SETTLED_NS", 5_000_000_000)
    # What such a disk tells about a file is the same after it was saved again.
    monkeypatch.setattr(change_ledger, "_stat_fingerprint", lambda found: found.st_size)
    original = ChangeLedger._path_content

    def read(ledger: ChangeLedger, path: Path):
        nonlocal later
        content = original(ledger, path)
        if path.name == "a.txt" and not later:
            path.write_bytes(b"again\n")
            later = 60_000_000_000  # So long the virus scanner takes for the other file.
        return content

    monkeypatch.setattr(ChangeLedger, "_path_content", read)
    _tree, left_out = _saved(root, tmp_path / "store")
    assert left_out == ("a.txt",)


def test_a_list_in_an_unknown_form_is_not_used(tmp_path: Path) -> None:
    source = tmp_path / "index"
    source.write_bytes(b"")
    assert known_files.read_index(source, tmp_path / "copy", lambda *_: b"other form\0") == {}


def _stored(ledger: ChangeLedger) -> set[str]:
    """Every content in the store, also what no restore point names."""
    listed = ledger._git(
        ["cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)"], check=True
    ).stdout.decode()
    return {line.split()[1] for line in listed.splitlines() if line.startswith("blob ")}


@pytest.mark.parametrize("limits", [{}, {"max_file_bytes": 5_000, "max_snapshot_bytes": 5_000}])
def test_what_is_left_out_leaves_nothing_in_the_store(
    tmp_path: Path, limits: dict[str, int]
) -> None:
    secrets = [".npmrc", ".aws/config", "auth.json", "kubeconfig", "netrc", "secrets.py", "K.PEM"]
    secrets += ["src/a.keystore", ".env", "ID_RSA"]
    root = _repository(
        tmp_path,
        {
            **TEXTS,
            **{name: f"key of {name}\n".encode() for name in secrets},
            "large.bin": b"large" * 2_000,
            **{f"part {number}": b"%d" % number * 1_500 for number in range(5)},
        },
    )
    kept = []
    for name, known in (("read", False), ("known", True)):
        with pytest.MonkeyPatch.context() as patch:
            if not known:
                patch.setattr(ChangeLedger, "_known_unchanged", lambda *_a, **_k: {})
            ledger = ChangeLedger(root, storage_root=tmp_path / name, **limits)
            omitted = ledger.ensure_baseline("one").omitted_paths
            kept.append(_stored(ledger))
    assert set(secrets) <= set(omitted)
    assert ("large.bin" in omitted) == bool(limits)
    assert kept[0] == kept[1]


def test_files_are_read_when_git_cannot_compare_them(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path, TEXTS)
    original = ChangeLedger._run_git

    def run(ledger: ChangeLedger, args: list[str], **kwargs):
        done = original(ledger, args, **kwargs)
        if "diff-files" in args:
            done.returncode = 128
        return done

    monkeypatch.setattr(ChangeLedger, "_run_git", run)
    tree = _saved(root, tmp_path / "known")
    assert reads.take() == sorted(TEXTS)
    assert tree == _saved_by_reading(root, tmp_path / "read")


def test_a_list_that_a_virus_scanner_still_holds_is_neither_removed_nor_written_again(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path, TEXTS)
    _write(root, "new.txt", b"new\n")
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()
    ledger = ChangeLedger(root, storage_root=tmp_path / "known")
    for name in ("unlink", "write_bytes"):
        original = getattr(Path, name)

        def held(path: Path, *args, original=original, **kwargs):
            if ledger.index_dir in path.parents and path.exists():
                raise PermissionError(13, "used by another process", str(path))  # As on Windows.
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, name, held)
    checkpoint = ledger.ensure_baseline("one")
    assert (ledger._tree_oid(checkpoint), checkpoint.omitted_paths) == expected
    assert reads.take() == ["new.txt"]


@pytest.mark.parametrize(("fraction", "expected"), [(0.25, []), (0.0, ["README.md"])])
def test_files_written_a_second_before_the_list_are_known_where_time_is_fine(
    tmp_path: Path, reads: _Reads, fraction: float, expected: list[str]
) -> None:
    """As in a fresh clone. A disk that counts whole seconds could hide a second change."""

    root = _repository(tmp_path, TEXTS)
    written = int(time.time()) - 5 + fraction
    os.utime(root / "README.md", (written, written))
    _git(root, "add", "-A")
    _git(root, "update-index", "--refresh")
    os.utime(root / ".git" / "index", (written + 1, written + 1))

    _saved(root, tmp_path / "known")
    assert reads.take() == expected


def test_git_knows_what_was_read_without_reading_it_again(tmp_path: Path) -> None:
    root = tmp_path / "Ordner"
    for name, content in TEXTS.items():
        _write(root, name, content)
    ledger = ChangeLedger(root, storage_root=tmp_path / "store")
    checkpoint = ledger.ensure_baseline("one")

    # Lists what the disk describes in another way than the index, without reading.
    every_detail = ["-c", "core.checkStat=default", "-c", "core.trustctime=true"]
    looked = ledger._git(
        [*every_detail, "diff-files", "--name-only", "-z"],
        env=ledger._session_git_env("one"),
        check=True,
    )
    assert looked.stdout == b""
    for name, content in TEXTS.items():
        shown = ledger._git(["show", f"{checkpoint.commit_oid}:{name}"], check=True)
        assert shown.stdout == content


def test_a_file_that_is_read_is_opened_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Ordner"
    for number in range(200):
        _write(root, f"{number}.txt", b"%d" % number)
    asked: list[str] = []
    original = ChangeLedger._run_git

    def run(ledger: ChangeLedger, args: list[str], **kwargs):
        asked.extend(args)
        return original(ledger, args, **kwargs)

    monkeypatch.setattr(ChangeLedger, "_run_git", run)
    _saved(root, tmp_path / "store")
    assert "--add" not in asked
    assert "add" not in asked


@pytest.mark.parametrize("refused", ["fast-import", "--index-info"])
def test_git_reads_the_files_itself_when_it_refuses_what_was_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    root = tmp_path / "Ordner"
    for name, content in TEXTS.items():
        _write(root, name, content)
    expected = _saved(root, tmp_path / "read")
    original = ChangeLedger._run_git

    def run(ledger: ChangeLedger, args: list[str], **kwargs):
        if refused in args:
            return subprocess.CompletedProcess(args, 128, b"", b"refused")
        return original(ledger, args, **kwargs)

    monkeypatch.setattr(ChangeLedger, "_run_git", run)
    assert _saved(root, tmp_path / "refused") == expected


@pytest.mark.skipif(os.name == "nt", reason="Windows makes no files with these names")
@pytest.mark.parametrize("known", [False, True])
def test_only_a_name_that_git_or_undo_cannot_take_is_left_out(tmp_path: Path, known: bool) -> None:
    names = {"git~1": b"short name\n", "a\\b.txt": b"no folder\n"}
    root = _repository(tmp_path, TEXTS)
    for name, content in names.items():
        _write(root, name, content)
    if known:
        _git(root, "-c", "core.protectNTFS=false", "add", "-A")
    ledger = ChangeLedger(root, storage_root=tmp_path / "store")

    checkpoint = ledger.ensure_baseline("one")
    assert {"git~1", "a/b.txt"} <= set(checkpoint.omitted_paths)
    assert set(ledger._tree_files(checkpoint.commit_oid)) == set(TEXTS)


def test_many_pictures_are_not_held_in_memory_together(tmp_path: Path) -> None:
    root = tmp_path / "Bilder"
    for number in range(160):
        _write(root, f"{number}.jpg", os.urandom(300_000))
    ledger = ChangeLedger(root, storage_root=tmp_path / "store")
    tracemalloc.start()
    try:
        checkpoint = ledger.ensure_baseline("one")
        _now, most = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(ledger._tree_files(checkpoint.commit_oid)) == 160
    # Several are read at once, each a part at a time, however many there are.
    assert most < 160 * 300_000 / 4


def test_a_large_file_is_let_go_as_soon_as_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Ordner"
    _write(root, "klein.txt", b"a" * 100)
    _write(root, "groß.txt", b"b" * 101)
    expected = _saved(root, tmp_path / "before")
    monkeypatch.setattr(change_ledger, "_HELD_FILE_BYTES", 100)
    handed_on: dict[str, bytes | None] = {}
    original = ChangeLedger._path_content

    def content(ledger: ChangeLedger, path: Path):
        found = original(ledger, path)
        handed_on[path.name] = found[1]
        return found

    monkeypatch.setattr(ChangeLedger, "_path_content", content)
    assert _saved(root, tmp_path / "store") == expected
    assert handed_on == {"klein.txt": b"a" * 100, "groß.txt": None}


def _packed_with_a_secret(tmp_path: Path) -> Path:
    """A packed repository in which Git keeps files as differences to a secret one."""
    lines = b"".join(b"line %d\n" % number for number in range(2_000))
    files = {**TEXTS, ".env.txt": lines + b"token\n" * 9}
    files |= {f"copy {number}.txt": lines + b"%d\n" % number for number in range(5)}
    root = _repository(tmp_path, files)
    _git(root, "gc", "-q", "--aggressive")
    packed = _git(root, "rev-parse", "HEAD:.env.txt", *[f"HEAD:copy {n}.txt" for n in range(5)])
    asked = ["cat-file", "--batch-check=%(deltabase)"]
    bases = subprocess.run(
        ["git", *asked], cwd=root, input=packed, check=True, capture_output=True, encoding="utf-8"
    ).stdout
    assert packed.split()[0] in bases.split()
    return root


@pytest.fixture
def read_only_files_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows removes no file that is marked read-only, and Git marks its packs."""
    unlink = os.unlink

    def refuse(path, *, dir_fd: int | None = None) -> None:
        found = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        if not found.st_mode & stat.S_IWRITE:
            raise PermissionError(errno.EACCES, "Access is denied", os.fspath(path))
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refuse)


def _left_behind(ledger: ChangeLedger) -> list[str]:
    """What lies in the store besides the lists of the chats and what Git finished."""
    lists = [path.name for path in ledger.index_dir.iterdir() if path.suffix != ".index"]
    return lists + [path.name for path in (ledger.git_dir / "objects").rglob("tmp_*")]


@pytest.mark.usefixtures("read_only_files_stay")
def test_files_that_git_keeps_as_they_are_come_in_one_pack(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _packed_with_a_secret(tmp_path)
    expected = _saved_by_reading(root, tmp_path / "read")
    wanted = _stored(ChangeLedger(root, storage_root=tmp_path / "read"))
    reads.take()

    def one_by_one(*_args: object) -> None:
        raise AssertionError("a content was copied by itself")

    monkeypatch.setattr(ChangeLedger, "_store", one_by_one)
    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == []
    # Not even what the others were kept as a difference to.
    ledger = ChangeLedger(root, storage_root=tmp_path / "known")
    assert _stored(ledger) == wanted
    assert ledger._git(["fsck", "--strict"], check=True).returncode == 0
    assert _left_behind(ledger) == []


def test_nothing_is_written_into_the_projects_repository(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path, TEXTS, "pack.packSizeLimit=1")
    # A new pack could not be written here, just as one could not be moved to another disk.
    (root / ".git" / "objects" / "pack").rmdir()
    (root / ".git" / "objects" / "pack").write_bytes(b"")
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()

    def one_by_one(*_args: object) -> None:
        raise AssertionError("a content was copied by itself")

    monkeypatch.setattr(ChangeLedger, "_store", one_by_one)
    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == []


@pytest.mark.parametrize("refused", ["pack-objects", "index-pack"])
def test_contents_are_copied_one_by_one_when_git_cannot_pack_them(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    root = _packed_with_a_secret(tmp_path)
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()
    for owner in (change_ledger, known_files):
        original = owner.run_patiently

        def run(command: list[str], original=original, **kwargs):
            if refused in command:
                return subprocess.CompletedProcess(command, 128, b"", b"refused")
            return original(command, **kwargs)

        monkeypatch.setattr(owner, "run_patiently", run)
    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == []


def test_what_the_store_has_already_is_not_taken_again(tmp_path: Path, reads: _Reads) -> None:
    pictures = {f"{number}.jpg": os.urandom(20_000) for number in range(20)}
    root = _repository(tmp_path, pictures)
    storage = tmp_path / "store"
    _saved(root, storage)
    # As after another branch was looked at and left again. One file is new.
    for name, content in {**pictures, "new.txt": b"new\n"}.items():
        os.utime(_write(root, name, content), (LONG_AGO - 60, LONG_AGO - 60))
    _git(root, "add", "-A")
    reads.take()

    second = _saved(root, storage, "two")
    assert reads.take() == []
    assert second == _saved_by_reading(root, tmp_path / "read")
    kept = (ChangeLedger(root, storage_root=storage).git_dir / "objects").rglob("*")
    assert sum(path.stat().st_size for path in kept if path.is_file()) < 2 * 20 * 20_000


def test_a_damaged_content_of_the_same_size_is_read_from_the_disk(
    tmp_path: Path, reads: _Reads
) -> None:
    root = _repository(tmp_path, {**TEXTS, "a.txt": b"right\n", "b.txt": b"wrong\n"})
    objects = []
    for name in ("a.txt", "b.txt"):
        oid = _git(root, "rev-parse", f"HEAD:{name}").strip()
        objects.append(root / ".git" / "objects" / oid[:2] / oid[2:])
    objects[0].chmod(0o600)
    objects[0].write_bytes(objects[1].read_bytes())
    expected = _saved_by_reading(root, tmp_path / "read")
    reads.take()

    assert _saved(root, tmp_path / "known") == expected
    assert "a.txt" in reads.take()


def _ending(monkeypatch: pytest.MonkeyPatch, step: str, error: Exception) -> list[list[str]]:
    """Let the Git command ``step`` end with ``error``. Returns what is started after it."""
    after: list[list[str]] = []
    ended = threading.Event()
    for owner in (change_ledger, known_files):
        original = owner.run_patiently

        def run(command: list[str], original=original, **kwargs):
            if ended.is_set():
                after.append(command)
            if step in command:
                ended.set()
                raise error
            return original(command, **kwargs)

        monkeypatch.setattr(owner, "run_patiently", run)
    return after


@pytest.mark.usefixtures("read_only_files_stay")
@pytest.mark.parametrize("step", ["pack-objects", "index-pack"])
def test_stopping_while_contents_are_copied_ends_it_at_once(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    root = _packed_with_a_secret(tmp_path)
    ledger = ChangeLedger(root, storage_root=tmp_path / "store")
    after = _ending(monkeypatch, step, CommandCancelledError(["git"]))
    with pytest.raises(CommandCancelledError):
        ledger.ensure_baseline("one")
    assert after == []
    assert reads.take() == []
    assert _left_behind(ledger) == []


@pytest.mark.usefixtures("read_only_files_stay")
def test_a_pack_that_git_never_finished_goes_when_no_one_can_be_writing_it(tmp_path: Path) -> None:
    root = _packed_with_a_secret(tmp_path)
    ledger = ChangeLedger(root, storage_root=tmp_path / "store")
    ledger.ensure_baseline("one")
    packs = ledger.git_dir / "objects" / "pack"
    for name, written in (("tmp_pack_old", LONG_AGO - 60), ("tmp_pack_new", time.time())):
        (packs / name).write_bytes(b"PACK")
        os.utime(packs / name, (written, written))
        (packs / name).chmod(0o444)

    again = ChangeLedger(root, storage_root=tmp_path / "store")
    assert _left_behind(again) == ["tmp_pack_new"]
    assert again._git(["fsck", "--strict"], check=True).returncode == 0


def test_the_files_are_read_when_the_repository_takes_too_long(
    tmp_path: Path, reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _packed_with_a_secret(tmp_path)
    expected = _saved_by_reading(root, tmp_path / "read")
    read = reads.take()
    _ending(monkeypatch, "pack-objects", subprocess.TimeoutExpired(["git"], 1))
    assert _saved(root, tmp_path / "known") == expected
    assert reads.take() == read
