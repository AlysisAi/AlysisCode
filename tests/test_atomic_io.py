from __future__ import annotations

import errno
import os
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

import alysis_code.atomic_io as atomic_io_mod
from alysis_code.atomic_io import (
    atomic_write_json,
    atomic_write_text,
    is_disk_full,
    is_disk_read_only,
    replace_file,
    set_aside,
    system_reason,
)


def test_atomic_write_text_replaces_existing_file_without_temp_leaks(tmp_path: Path) -> None:
    target = tmp_path / "artifact.txt"
    target.write_text("before\n", encoding="utf-8")

    atomic_write_text(target, "after\n")

    assert target.read_text(encoding="utf-8") == "after\n"
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not portable to Windows")
def test_atomic_write_text_preserves_existing_file_mode(tmp_path: Path) -> None:
    target = tmp_path / "artifact.txt"
    target.write_text("before\n", encoding="utf-8")
    target.chmod(0o640)

    atomic_write_text(target, "after\n")

    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_atomic_write_json_overwrites_existing_file_atomically(tmp_path: Path) -> None:
    target = tmp_path / "artifact.json"
    target.write_text('{"before": true}\n', encoding="utf-8")

    atomic_write_json(target, {"after": True, "value": 3})

    assert target.read_text(encoding="utf-8") == '{\n  "after": true,\n  "value": 3\n}\n'
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_write_helpers_create_parent_dirs(tmp_path: Path) -> None:
    text_target = tmp_path / "nested" / "artifacts" / "artifact.txt"
    json_target = tmp_path / "nested" / "artifacts" / "artifact.json"

    atomic_write_text(text_target, "created\n")
    atomic_write_json(json_target, {"ok": True})

    assert text_target.read_text(encoding="utf-8") == "created\n"
    assert json_target.read_text(encoding="utf-8") == '{\n  "ok": true\n}\n'
    assert list(text_target.parent.glob(f".{text_target.name}.*.tmp")) == []
    assert list(json_target.parent.glob(f".{json_target.name}.*.tmp")) == []


def test_atomic_write_text_cleans_temp_file_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "artifact.txt"

    def fail_replace(_src: Path, _dst: Path) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr("alysis_code.atomic_io.os.replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        atomic_write_text(target, "after\n")

    assert target.exists() is False
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_atomic_write_text_preserves_newlines_exactly(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "artifact.txt"
    original_fdopen = atomic_io_mod.os.fdopen
    captured: dict[str, str | None] = {"newline": None}

    def recording_fdopen(*args, **kwargs):  # type: ignore[no-untyped-def]
        captured["newline"] = kwargs.get("newline")
        return original_fdopen(*args, **kwargs)

    monkeypatch.setattr("alysis_code.atomic_io.os.fdopen", recording_fdopen)

    atomic_write_text(target, "line1\r\nline2\n")

    assert captured["newline"] == ""
    assert target.read_bytes() == b"line1\r\nline2\n"


def test_atomic_write_text_raises_on_real_directory_fsync_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("directory fsync is not attempted on Windows")

    target = tmp_path / "artifact.txt"
    real_open = atomic_io_mod.os.open
    real_fsync = atomic_io_mod.os.fsync
    sentinel_dir_fd = 999_999

    def open_wrapper(path, flags, mode=0o777):  # type: ignore[no-untyped-def]
        if Path(path) == tmp_path and flags == atomic_io_mod.os.O_RDONLY:
            return sentinel_dir_fd
        return real_open(path, flags, mode)

    def fsync_wrapper(fd: int) -> None:
        if fd == sentinel_dir_fd:
            raise OSError(5, "directory fsync failed")
        real_fsync(fd)

    monkeypatch.setattr("alysis_code.atomic_io.os.open", open_wrapper)
    monkeypatch.setattr("alysis_code.atomic_io.os.fsync", fsync_wrapper)
    monkeypatch.setattr("alysis_code.atomic_io.os.close", lambda _fd: None)

    with pytest.raises(OSError, match="directory fsync failed"):
        atomic_write_text(target, "after\n")

    assert target.read_text(encoding="utf-8") == "after\n"
    assert list(tmp_path.glob(f".{target.name}.*.tmp")) == []


def test_system_reason_goes_by_the_error_number_also_behind_other_errors() -> None:
    refused = OSError(errno.ENOSPC, "Не хватает места на диске")
    assert system_reason(refused) == os.strerror(errno.ENOSPC)
    try:
        try:
            raise refused
        except OSError as exc:
            raise RuntimeError("could not save") from exc
    except RuntimeError as outer:
        assert system_reason(outer) == os.strerror(errno.ENOSPC)
    assert system_reason(OSError("no number")) == ""
    assert system_reason(ValueError("something else")) == ""
    assert is_disk_full(refused) and not is_disk_read_only(refused)
    assert is_disk_read_only(OSError(errno.EROFS, "x")) and not is_disk_full(
        OSError(errno.EROFS, "x")
    )
    assert not is_disk_full(ConnectionRefusedError(errno.ECONNREFUSED, "x"))


def test_system_reason_knows_a_full_disk_from_a_database(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "small.db", isolation_level=None)
    try:
        connection.execute("create table kept (text)")
        connection.execute("pragma max_page_count = 2")
        with pytest.raises(sqlite3.Error) as refused:
            connection.execute("insert into kept values (?)", ("x" * 50_000,))
    finally:
        connection.close()
    assert system_reason(refused.value) == os.strerror(errno.ENOSPC)


def _held(times: int, winerror: int, monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Windows refuses the next ``times`` moves; returns the waits between them."""
    real, left, waits = os.replace, [times], []

    def replace(source: object, target: object) -> None:
        if left[0]:
            left[0] -= 1
            error = PermissionError(errno.EACCES, "Η πρόσβαση δεν επιτρέπεται", str(source))
            error.winerror = winerror
            raise error
        real(source, target)

    monkeypatch.setattr("alysis_code.atomic_io.os.replace", replace)
    monkeypatch.setattr("alysis_code.atomic_io.time.sleep", waits.append)
    return waits


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_a_file_another_program_holds_for_a_moment_is_still_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int
) -> None:
    path = tmp_path / "ρυθμίσεις.json"
    path.write_text("παλιό", encoding="utf-8")
    waits = _held(3, winerror, monkeypatch)
    atomic_write_text(path, "νέο")
    assert path.read_text(encoding="utf-8") == "νέο"
    assert len(waits) == 3
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]


def test_a_damaged_file_another_program_holds_is_still_set_aside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "réglages.json"
    path.write_text("{", encoding="utf-8")
    _held(2, 32, monkeypatch)
    set_aside(path)
    assert [entry.name for entry in tmp_path.iterdir()] == ["réglages.unreadable-1.json"]


def test_a_file_that_stays_held_is_refused_and_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    path.write_text("old", encoding="utf-8")
    waits = _held(1000, 5, monkeypatch)
    with pytest.raises(PermissionError):
        atomic_write_text(path, "new")
    assert path.read_text(encoding="utf-8") == "old"
    assert sum(waits) <= 0.6
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]


def test_other_errors_are_not_tried_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = tmp_path / "a", tmp_path / "b"
    source.write_text("x", encoding="utf-8")
    waits = _held(1, 112, monkeypatch)  # A full disk.
    with pytest.raises(OSError):
        replace_file(source, target)
    assert waits == []


@pytest.mark.skipif(os.name != "nt", reason="Only Windows refuses to move an open file.")
def test_windows_saves_and_deletes_once_the_other_program_lets_go(tmp_path: Path) -> None:
    from alysis_code.tools.fs import _publish_regular_file_no_replace

    path = tmp_path / "ανοιχτό.json"
    path.write_text("old", encoding="utf-8")
    for change in (
        lambda: atomic_write_text(path, "new"),
        lambda: _publish_regular_file_no_replace(path, tmp_path / "moved.json"),
    ):
        reader = path.open("rb")
        timer = threading.Timer(0.1, reader.close)
        timer.start()
        try:
            change()
        finally:
            timer.join()
    assert [entry.name for entry in tmp_path.iterdir()] == ["moved.json"]
    assert (tmp_path / "moved.json").read_text(encoding="utf-8") == "new"
