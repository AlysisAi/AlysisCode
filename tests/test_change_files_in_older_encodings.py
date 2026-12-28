"""Files that older Windows programs saved can be changed, and stay in their encoding."""

from __future__ import annotations

import hashlib
from dataclasses import asdict
from pathlib import Path

import pytest

from alysis_code.interrupted_writes import touched_files
from alysis_code.tools.fs import FsError, prepare_fs_edit, prepare_fs_write
from tests.test_fs_file_ops_tool import _build_tools

# (encoding, a line of the file, the same line changed)
CASES = [
    ("windows-1252", "Köln;Straße 5;2,50 €", "München;Straße 5;2,80 €"),
    ("windows-1253", "Καφές 2,50 ευρώ", "Καφές 2,80 ευρώ και τσάι"),
    ("windows-1251", "Москва;цена 100", "Санкт-Петербург;цена 100"),
    ("windows-1250", "Łódź;żółty", "Kraków;żółty"),
    ("shift_jis", "東京;価格100円", "大阪;価格200円"),
    ("gb18030", "北京;价格100元", "上海;价格200元"),
]


def _file(root: Path, encoding: str, line: str) -> Path:
    path = root / "τιμές.txt"
    path.write_bytes(f"a\r\n{line}\r\nb\r\n".encode(encoding))
    return path


@pytest.mark.parametrize(("encoding", "line", "changed"), CASES)
def test_an_edit_keeps_the_encoding_the_file_was_read_in(
    tmp_path: Path, encoding: str, line: str, changed: str
) -> None:
    path = _file(tmp_path, encoding, line)
    tools = _build_tools(tmp_path)
    edit = {
        "path": path.name,
        "edits": [{"op": "replace_exact", "target": line, "replacement": changed}],
    }
    before = path.read_bytes()

    with pytest.raises(FsError, match="Read it with fs_read"):
        tools["fs_edit"].run(edit)
    assert path.read_bytes() == before

    assert line in tools["fs_read"].run({"path": path.name, "encoding": encoding})["content"]
    tools["fs_edit"].run(edit)

    assert path.read_bytes() == f"a\r\n{changed}\r\nb\r\n".encode(encoding)


@pytest.mark.parametrize(("encoding", "line", "changed"), CASES)
def test_writing_it_anew_keeps_the_encoding_too(
    tmp_path: Path, encoding: str, line: str, changed: str
) -> None:
    path = _file(tmp_path, encoding, line)
    tools = _build_tools(tmp_path)
    tools["fs_read"].run({"path": path.name, "encoding": encoding})

    result = tools["fs_write"].run({"path": path.name, "content": f"{changed}\n"})

    assert path.read_bytes() == f"{changed}\r\n".encode(encoding)
    assert "Saved as " in result["encoding_note"]


@pytest.mark.parametrize(("encoding", "line", "changed"), CASES)
def test_a_new_file_is_saved_in_the_encoding_asked_for_and_changed_in_it(
    tmp_path: Path, encoding: str, line: str, changed: str
) -> None:
    tools = _build_tools(tmp_path)

    tools["fs_write"].run({"path": "νέο.csv", "content": f"{line}\n", "encoding": encoding})
    assert (tmp_path / "νέο.csv").read_bytes() == f"{line}\n".encode(encoding)

    edit = {"op": "replace_exact", "target": line, "replacement": changed}
    tools["fs_edit"].run({"path": "νέο.csv", "edits": [edit]})
    assert (tmp_path / "νέο.csv").read_bytes() == f"{changed}\n".encode(encoding)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
def test_a_file_can_be_moved_to_another_encoding(tmp_path: Path, encoding: str) -> None:
    path = _file(tmp_path, "windows-1253", "Καφές")
    text = "a\r\nΚαφές\r\nb\r\n"
    tools = _build_tools(tmp_path)
    tools["fs_read"].run({"path": path.name, "encoding": "windows-1253"})

    tools["fs_write"].run({"path": path.name, "content": text, "encoding": encoding})

    assert path.read_bytes() == text.encode(encoding)
    assert tools["fs_read"].run({"path": path.name})["content"].removeprefix("\ufeff") == text


def test_an_unknown_encoding_is_refused_before_anything_is_written(tmp_path: Path) -> None:
    with pytest.raises(FsError, match="Unknown text encoding: κάτι"):
        _build_tools(tmp_path)["fs_write"].run(
            {"path": "a.txt", "content": "a", "encoding": "κάτι"}
        )
    assert not (tmp_path / "a.txt").exists()


def test_the_change_that_is_shown_has_the_real_letters(tmp_path: Path) -> None:
    path = _file(tmp_path, "windows-1253", "Καφές")

    prepared = prepare_fs_edit(
        root=tmp_path,
        path=path.name,
        edits=[{"op": "append", "content": "Τσάι\n"}],
        read_as="windows-1253",
    )

    assert prepared.original_content == "a\r\nΚαφές\r\nb\r\n"
    assert prepared.updated_content == "a\r\nΚαφές\r\nb\r\nΤσάι\r\n"
    # What is noted before the write, to take an interrupted one back, are the file's bytes.
    [noted] = touched_files("fs_edit_prepared", asdict(prepared))
    expected = "a\r\nΚαφές\r\nb\r\nΤσάι\r\n".encode("windows-1253")
    assert noted.after == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize("tool", ["fs_edit", "fs_write"])
def test_a_character_the_encoding_lacks_is_named_and_nothing_is_saved(
    tmp_path: Path, tool: str
) -> None:
    path = _file(tmp_path, "windows-1252", "Köln")
    tools = _build_tools(tmp_path)
    tools["fs_read"].run({"path": path.name, "encoding": "windows-1252"})
    before = path.read_bytes()
    change = {"content": "Αθήνα 😀"} if tool == "fs_write" else {}
    if tool == "fs_edit":
        change = {"edits": [{"op": "append", "content": "Αθήνα 😀"}]}

    with pytest.raises(FsError, match="Nothing was saved.*cp1252.*Α θ ή ν α 😀"):
        tools[tool].run({"path": path.name, **change})

    assert path.read_bytes() == before


def test_an_encoding_that_would_change_other_bytes_is_not_used(tmp_path: Path) -> None:
    path = tmp_path / "data.txt"
    path.write_bytes(b"caf\xe9 \x81\n")  # 0x81 has no meaning in windows-1252.

    with pytest.raises(FsError, match="only ASCII text"):
        prepare_fs_edit(
            root=tmp_path,
            path=path.name,
            edits=[{"op": "append", "content": "é"}],
            read_as="windows-1252",
        )


def test_a_file_that_is_utf8_by_now_stays_utf8(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_text("Köln\n", encoding="utf-8")

    prepared = prepare_fs_write(
        root=tmp_path, path=path.name, content="Αθήνα\n", read_as="windows-1252"
    )

    assert (prepared.encoding, prepared.content) == ("utf-8", "Αθήνα\n")
