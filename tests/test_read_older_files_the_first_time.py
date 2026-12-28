"""A list from an older Windows program is read in this computer's own encoding at once, where
its words fit. Everywhere else the reader is told how it reads in the usual ones, as before."""

from __future__ import annotations

import locale
from pathlib import Path

import pytest

from alysis_code.documents.reading import read_document
from alysis_code.text_file_encoding import usual_encoding
from alysis_code.tools.fs import fs_read
from tests.test_fs_file_ops_tool import _build_tools

TEXTS = {
    "cp1252": "Empfänger;Stadt\r\nMüller;Köln\r\nL’été à Besançon;«Où ?»\r\nBürobedarf Weiß;12 m²\r\n",
    "cp1253": "Όνομα;Πόλη\r\nΓιώργος Παππάς;Αθήνα\r\nΆννα;20 °C\r\n",
    "cp1251": "Фамилия;Город\r\nИванов;Санкт-Петербург\r\n",
    "cp1250": "Příjmení;Město\r\nDvořák;Plzeň\r\nŻółć;Łódź\r\n",
    "cp932": "氏名;住所\r\n山田太郎;東京都\r\n",
}


@pytest.fixture
def computer(monkeypatch: pytest.MonkeyPatch):
    def uses(encoding: str) -> None:
        monkeypatch.setattr(locale, "getencoding", lambda: encoding)

    return uses


@pytest.mark.parametrize("encoding", TEXTS)
@pytest.mark.parametrize("lines", [{}, {"start_line": 1}])
def test_the_computers_own_encoding_is_read_at_once(tmp_path: Path, computer, encoding, lines):
    computer(encoding)
    (tmp_path / "list.csv").write_bytes(TEXTS[encoding].encode(encoding))
    read = fs_read(root=tmp_path, path="list.csv", include_line_numbers=False, **lines)
    assert read["content"] == TEXTS[encoding]
    assert read["encoding"] == encoding
    assert "If its words make no sense" in read["encoding_note"]


@pytest.mark.parametrize(
    ("computers", "files"),
    [
        ("cp1252", "cp1253"),
        ("cp1252", "cp1251"),
        ("cp1252", "cp1250"),
        ("cp1253", "cp1252"),
        ("cp1251", "cp1252"),
        ("cp1252", "cp932"),
        ("utf-8", "cp1252"),
        ("utf-8", "cp1253"),
        ("ascii", "cp1251"),
    ],
)
def test_a_file_from_another_region_is_not_guessed(tmp_path: Path, computer, computers, files):
    computer(computers)
    (tmp_path / "list.csv").write_bytes(TEXTS[files].encode(files))
    read = fs_read(root=tmp_path, path="list.csv")
    assert read["encoding"] == "unknown"
    assert "were not read" in read["encoding_note"]


@pytest.mark.parametrize("encoding", TEXTS)
def test_a_document_read_does_the_same(tmp_path: Path, computer, encoding) -> None:
    computer(encoding)
    (tmp_path / "list.csv").write_bytes(TEXTS[encoding].encode(encoding))
    read = str(read_document(tmp_path, "list.csv"))
    first, last = TEXTS[encoding].split()[0], TEXTS[encoding].split()[-1]
    assert first in read and last in read
    assert f"read as {encoding}" in read

    computer("utf-8")
    assert "Never guess them" in str(read_document(tmp_path, "list.csv"))


def test_a_part_of_a_long_file_is_read_so_too(tmp_path: Path, computer) -> None:
    computer("cp1253")
    line = "Καφές;2,50 ευρώ\n"
    (tmp_path / "τιμές.csv").write_bytes(line.encode("cp1253") * 3_000)
    read = fs_read(root=tmp_path, path="τιμές.csv", start_line=2_000, max_lines=2)
    assert read["content"] == f"2000: {line}2001: {line}"
    whole = fs_read(root=tmp_path, path="τιμές.csv", max_bytes=1_000)
    assert whole["encoding"] == "cp1253"
    assert whole["truncated"] is True
    assert whole["content"].startswith(line * 3)


def test_utf8_stays_utf8(tmp_path: Path, computer) -> None:
    computer("cp1253")
    (tmp_path / "a.txt").write_text("Καφές\n", encoding="utf-8")
    assert "encoding" not in fs_read(root=tmp_path, path="a.txt")


@pytest.mark.parametrize("data", [b"20 \xb0C\n", b"soft\xadhyphen", b"l\xb4ami", b"\xa9 Firma"])
def test_ordinary_signs_are_no_marks_of_another_region(computer, data: bytes) -> None:
    computer("cp1252")
    assert usual_encoding(data) == "cp1252"


def test_a_change_after_that_one_read_keeps_the_encoding(tmp_path: Path, computer) -> None:
    computer("cp1253")
    path = tmp_path / "τιμές.txt"
    path.write_bytes("Καφές 2,50 ευρώ\r\nΤσάι 2,00 ευρώ\r\n".encode("cp1253"))
    tools = _build_tools(tmp_path)
    assert "Καφές 2,50" in tools["fs_read"].run({"path": path.name})["content"]
    edit = {"op": "replace_exact", "target": "Καφές 2,50", "replacement": "Ζεστός καφές 2,80"}
    tools["fs_edit"].run({"path": path.name, "edits": [edit]})
    assert path.read_bytes() == "Ζεστός καφές 2,80 ευρώ\r\nΤσάι 2,00 ευρώ\r\n".encode("cp1253")
