"""An edit changes what it names and nothing else, whatever the file's encoding or line breaks."""

from __future__ import annotations

import codecs
import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from alysis_code import committed_edits
from alysis_code.host_read_worker import execute_write
from alysis_code.tools.fs import FsError, fs_edit, fs_read, prepare_fs_edit

_PORT = {"op": "replace_exact", "target": "port=80", "replacement": "port=81"}


def _edit(root: Path, data: bytes, *edits: dict[str, Any]) -> bytes:
    (root / "file.txt").write_bytes(data)
    fs_edit(root=root, path="file.txt", edits=list(edits))
    return (root / "file.txt").read_bytes()


@pytest.mark.parametrize(
    ("text", "encoding"),
    [
        ("Τίτλος έργου\nport=80\nΤέλος\n", "cp1253"),
        ("Größe in Metern\nport=80\n", "cp1252"),
        ("設定ファイル\nport=80\n", "shift_jis"),
        ("设置\nport=80\n", "gbk"),
        ("Настройки\nport=80\n", "koi8-r"),
        ("Τίτλος\r\nport=80\r\n", "utf-16"),
        ("Τίτλος\nport=80\n", "utf-8-sig"),
        ("Τίτλος\nport=80\n", "utf-8"),
    ],
)
@pytest.mark.parametrize(
    "edit",
    [_PORT, {"op": "replace_lines", "start_line": 2, "end_line": 2, "replacement": "port=81"}],
)
def test_an_edit_leaves_text_in_any_encoding_as_it_was(
    tmp_path: Path, text: str, encoding: str, edit: dict[str, Any]
) -> None:
    result = _edit(tmp_path, text.encode(encoding), edit)
    assert result == text.replace("port=80", "port=81").encode(encoding)


def test_big_endian_utf16_and_binary_bytes_survive_an_edit(tmp_path: Path) -> None:
    marked = codecs.BOM_UTF16_BE + "Ωμέγα\nport=80\n".encode("utf-16-be")
    assert _edit(tmp_path, marked, _PORT) == marked.replace(
        "80".encode("utf-16-be"), "81".encode("utf-16-be")
    )
    binary = bytes(range(256)) + b"port=80" + bytes(range(256))
    assert _edit(tmp_path, binary, _PORT) == binary.replace(b"port=80", b"port=81")


def test_new_text_is_written_in_the_files_own_unicode_encoding(tmp_path: Path) -> None:
    result = _edit(tmp_path, "Αρχή\r\n".encode("utf-16"), {"op": "append", "content": "Συνέχεια\n"})
    assert result == "Αρχή\r\nΣυνέχεια\r\n".encode("utf-16")


def test_text_an_unnamed_encoding_cannot_take_is_refused_untouched(tmp_path: Path) -> None:
    original = "Τίτλος\nport=80\n".encode("cp1253")
    with pytest.raises(FsError, match="not UTF-8 text"):
        _edit(tmp_path, original, {**_PORT, "replacement": "θύρα=81"})
    assert (tmp_path / "file.txt").read_bytes() == original


@pytest.mark.parametrize(
    "edit",
    [
        {"op": "prepend", "content": "# Νέο\n"},
        {"op": "insert_before_line", "line": 1, "content": "# Νέο\n"},
        {"op": "replace_exact", "target": "\ufeffusing A;", "replacement": "# Νέο\nusing A;"},
    ],
)
def test_a_byte_order_mark_stays_at_the_start(tmp_path: Path, edit: dict[str, Any]) -> None:
    result = _edit(tmp_path, "using A;\n".encode("utf-8-sig"), edit)
    assert result == "# Νέο\nusing A;\n".encode("utf-8-sig")


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\x85", "\x0c", "\x0b", "\x1e"])
def test_line_edits_count_lines_the_way_the_reader_numbers_them(
    tmp_path: Path, separator: str
) -> None:
    text = f"α{separator}β\n{separator}\nold\nlast\n"
    (tmp_path / "file.txt").write_text(text, encoding="utf-8", newline="")
    shown = fs_read(root=tmp_path, path="file.txt", start_line=3, end_line=3)
    assert shown["content"] == "3: old\n"
    result = _edit(
        tmp_path,
        text.encode(),
        {"op": "replace_lines", "start_line": 3, "end_line": 3, "replacement": "new\n"},
    )
    assert result == text.replace("old", "new").encode()


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (
            {"op": "replace_exact", "target": "a\nβ", "replacement": "a\nγ\nδ"},
            "a\r\nγ\r\nδ\r\nc\r\n",
        ),
        ({"op": "insert_after_line", "line": 1, "content": "x\ny\n"}, "a\r\nx\r\ny\r\nβ\r\nc\r\n"),
        ({"op": "append", "content": "d\n"}, "a\r\nβ\r\nc\r\nd\r\n"),
        # Written out, a line break is what the edit says it is.
        ({"op": "replace_exact", "target": "a\r\n", "replacement": "a\n"}, "a\nβ\r\nc\r\n"),
    ],
)
def test_an_edit_follows_windows_line_endings(
    tmp_path: Path, edit: dict[str, Any], expected: str
) -> None:
    assert _edit(tmp_path, "a\r\nβ\r\nc\r\n".encode(), edit) == expected.encode()


def test_a_file_with_mixed_line_endings_is_edited_literally(tmp_path: Path) -> None:
    result = _edit(tmp_path, b"a\r\nb\nc\n", {"op": "append", "content": "d\n"})
    assert result == b"a\r\nb\nc\nd\n"


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        ({"op": "replace_lines", "start_line": 1, "end_line": 1, "replacement": "Α"}, "Α\nb"),
        ({"op": "replace_lines", "start_line": 2, "end_line": 2, "replacement": "Β"}, "a\nΒ"),
        ({"op": "insert_before_line", "line": 2, "content": "x"}, "a\nx\nb"),
        ({"op": "insert_after_line", "line": 1, "content": "x"}, "a\nx\nb"),
        ({"op": "insert_after_line", "line": 2, "content": "x\n"}, "a\nb\nx\n"),
        ({"op": "insert_after_line", "line": 2, "content": ""}, "a\nb"),
    ],
)
def test_whole_line_edits_never_join_two_lines(
    tmp_path: Path, edit: dict[str, Any], expected: str
) -> None:
    assert _edit(tmp_path, b"a\nb", edit) == expected.encode()


@pytest.mark.parametrize("options", [{}, {"start_line": 1}])
def test_a_utf16_file_is_read_as_its_text(tmp_path: Path, options: dict[str, Any]) -> None:
    text = "Αναφορά 🦉\r\n第二行\r\n" * 3000
    (tmp_path / "file.txt").write_bytes(text.encode("utf-16"))
    result = fs_read(
        root=tmp_path, path="file.txt", max_bytes=1000, include_line_numbers=False, **options
    )
    assert result["truncated"] is True
    assert result["content"]
    assert text.startswith(result["content"])


@pytest.mark.parametrize("options", [{}, {"start_line": 1}])
def test_text_that_could_not_be_read_is_not_passed_off_as_the_file(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    path = tmp_path / "file.txt"
    path.write_bytes("Τίτλος\n".encode("cp1253"))
    assert "not UTF-8" in fs_read(root=tmp_path, path="file.txt", **options)["encoding_note"]
    # A file that really holds the replacement character is fine.
    path.write_bytes("Τίτλος \ufffd\n".encode())
    assert "encoding" not in fs_read(root=tmp_path, path="file.txt", **options)


def test_a_character_cut_by_the_byte_ceiling_is_not_shown_as_damage(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_text("Τίτλος", encoding="utf-8")
    result = fs_read(root=tmp_path, path="file.txt", max_bytes=5)
    assert result["content"] == "Τί"
    assert "not UTF-8" not in result["note"]


def test_the_recorded_identity_is_that_of_the_written_bytes(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    with committed_edits.observe(tmp_path, seen.append):
        written = _edit(tmp_path, "Τίτλος\nport=80\n".encode("cp1253"), _PORT)
    assert seen[0]["after"] == hashlib.sha256(written).hexdigest()


@pytest.mark.parametrize("encoding", ["cp1253", "utf-16", "utf-8-sig"])
def test_the_contained_file_worker_keeps_the_encoding_too(tmp_path: Path, encoding: str) -> None:
    before = "Τίτλος\nport=80\n".encode(encoding)
    (tmp_path / "file.txt").write_bytes(before)
    prepared = prepare_fs_edit(root=tmp_path, path="file.txt", edits=[_PORT])
    fields = {k: v for k, v in asdict(prepared).items() if k not in {"root_obj", "path_obj"}}
    # The launcher sends the request to the worker as ASCII JSON.
    request = json.loads(json.dumps(fields, ensure_ascii=True))

    with committed_edits.observe(tmp_path, lambda _evidence: None):
        expected = committed_edits.expected_worker_edit(tmp_path, "fs_edit_prepared", request)
        execute_write("fs_edit_prepared", request, tmp_path)

    written = (tmp_path / "file.txt").read_bytes()
    assert written == "Τίτλος\nport=81\n".encode(encoding)
    assert expected is not None and expected["after"] == hashlib.sha256(written).hexdigest()
