"""Writing and changing files keeps the way they end their lines."""

from __future__ import annotations

import codecs
import hashlib
from dataclasses import asdict
from pathlib import Path

import pytest

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.interrupted_writes import touched_files
from alysis_code.tools.fs import FsError, fs_edit, fs_write, prepare_fs_write


def _file(root: Path, data: bytes, name: str = "εκκίνηση.bat") -> Path:
    path = root / name
    path.write_bytes(data)
    return path


def _replace(root: Path, target: str, replacement: str, **more: object) -> None:
    fs_edit(
        root=root,
        path="εκκίνηση.bat",
        edits=[{"op": "replace_exact", "target": target, "replacement": replacement, **more}],
    )


@pytest.mark.parametrize(
    ("mark", "codec"),
    [(b"", "utf-8"), (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le")],
)
def test_a_windows_file_written_anew_stays_one(tmp_path: Path, mark: bytes, codec: str) -> None:
    path = _file(tmp_path, mark + "@echo off\r\necho Καλημέρα\r\n".encode(codec))
    new = "@echo off\necho Grüße\necho 日本\n"
    prepared = prepare_fs_write(root=tmp_path, path=path.name, content=new)
    result = fs_write(root=tmp_path, path=path.name, content=new)

    assert path.read_bytes() == mark + new.replace("\n", "\r\n").encode(codec)
    assert "Windows line endings" in result["line_endings_note"]
    [noted] = touched_files("fs_write_prepared", asdict(prepared))
    assert noted.after == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("before", "given"),
    [
        (None, "α\nβ\n"),
        (b"", "α\nβ\n"),
        (b"a\nb\n", "α\nβ\n"),
        (b"a\r\nb\n", "α\nβ\n"),
        (b"a\r\nb\r\n", "α\r\nβ\r\n"),
        (b"a\r\nb\r\n", "α\r\nβ\n"),
        (b"a\r\nb\r\n", "α"),
    ],
)
def test_otherwise_the_text_is_saved_as_given(
    tmp_path: Path, before: bytes | None, given: str
) -> None:
    if before is not None:
        _file(tmp_path, before)
    result = fs_write(root=tmp_path, path="εκκίνηση.bat", content=given)
    assert (tmp_path / "εκκίνηση.bat").read_bytes() == given.encode("utf-8")
    assert "line_endings_note" not in result


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("α\r\nβ\nγ\r\n", "α\r\nδ\r\nε\nγ\r\n"),
        ("x\nα\r\nβ\r\nγ\n", "x\nα\r\nδ\r\nε\r\nγ\n"),
        ("α\rβ\rγ\r", "α\rδ\rε\rγ\r"),
    ],
)
def test_lines_are_found_in_a_file_that_mixes_its_line_ends(
    tmp_path: Path, before: str, after: str
) -> None:
    path = _file(tmp_path, before.encode("utf-8"))
    _replace(tmp_path, "α\nβ", "α\nδ\nε")
    assert path.read_bytes().decode("utf-8") == after


def test_several_equal_places_need_their_number_as_before(tmp_path: Path) -> None:
    path = _file(tmp_path, "α\r\nβ\r\n-\nα\r\nβ\r\n".encode())
    with pytest.raises(FsError, match="matched 2 times"):
        _replace(tmp_path, "α\nβ", "γ")
    _replace(tmp_path, "α\nβ", "γ", expected_match_count=2)
    assert path.read_bytes() == "γ\r\n-\nγ\r\n".encode()


def test_places_that_end_their_lines_differently_are_not_guessed(tmp_path: Path) -> None:
    before = "α\r\nβ\r\nα\nβ!\r\n".encode()
    path = _file(tmp_path, before)
    with pytest.raises(FsError, match="fits 2 places"):
        _replace(tmp_path, "α\r\nβ".replace("\r\n", "\r"), "γ")
    assert path.read_bytes() == before


def test_text_that_is_not_there_is_still_not_found(tmp_path: Path) -> None:
    _file(tmp_path, "α\r\nβ\n".encode())
    with pytest.raises(FsError, match="matched 0 times"):
        _replace(tmp_path, "α\nγ", "δ")


def test_only_the_changed_line_is_shown_as_changed(tmp_path: Path) -> None:
    root = tmp_path / "έργο"
    root.mkdir()
    lines = [f"γραμμή {number}" for number in range(40)]
    path = _file(root, "".join(f"{line}\r\n" for line in lines).encode())
    lines[20] = "νέα γραμμή"
    session = create_session(
        cfg=AppConfig(model="test-model", stream=False, skills_enabled=False),
        root=root,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=False,
        api_key_override="offline-test-placeholder",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="line-ends",
    )
    try:
        content = "".join(f"{line}\n" for line in lines)
        result = session.tools["fs_write"].run({"path": path.name, "content": content})
        [shown] = [
            event["payload"]["diff"]
            for event in session.store.events_snapshot()
            if event["type"] == "diff_preview"
        ]
    finally:
        session.close()
    changed = [
        line for line in shown.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    assert changed == ["-γραμμή 20", "+νέα γραμμή"]
    assert "warning" not in result
    assert path.read_bytes() == content.replace("\n", "\r\n").encode()
