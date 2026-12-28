"""Names in a ZIP archive show in their own letters, whichever program packed it."""

from __future__ import annotations

import io
import zipfile

import pytest

from alysis_code.documents.formats import zip_names
from alysis_code.documents.reading import extract_inside, file_inside
from alysis_code.office.operations import run_operation


def _packed(folder, names, encoding):
    """An archive as programs write it that store names in ``encoding`` without saying so."""
    out, stored = io.BytesIO(), {}
    with zipfile.ZipFile(out, "w") as archive:
        for number, name in enumerate(names):
            raw = name.encode(encoding)
            stand_in = f"{number:03}".ljust(len(raw), "x")
            stored[stand_in.encode()] = raw
            archive.writestr(stand_in, f"content {number}")
    data = out.getvalue()
    for stand_in, raw in stored.items():
        data = data.replace(stand_in, raw)
    (folder / "a.zip").write_bytes(data)
    return data


def _read(folder, **more):
    arguments = {"action": "read", "source": "a.zip", **more}
    return run_operation(folder, arguments, read_guard=str, write_guard=str)


NAMES = ["Έσοδα/Τιμολόγιο Ιουλίου.txt", "請求書.txt", "Relevé août.txt", "Отчёт.txt", "plain.txt"]


def test_names_stored_as_utf8_without_the_mark_are_read_and_the_missing_mark_is_said(tmp_path):
    _packed(tmp_path, NAMES, "utf-8")
    found = _read(tmp_path)
    assert all(f"{name}\t9 bytes" in found["text"] for name in NAMES)
    assert "lack the mark" in found["note"]
    for number, name in enumerate(NAMES):
        assert f"content {number}" in _read(tmp_path, inside=name)["text"]


def test_an_archive_that_marks_its_names_gets_no_note(tmp_path):
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as archive:
        for name in NAMES:
            archive.writestr(name, "x")
    found = _read(tmp_path)
    assert all(name in found["text"] for name in NAMES)
    assert "Names in this archive" not in found["note"]


@pytest.mark.parametrize(
    ("encoding", "name"),
    [
        ("cp737", "Τιμολόγιο Ιουλίου.txt"),
        ("cp866", "Отчёт за июль.txt"),
        ("shift_jis", "請求書.txt"),
        ("cp850", "Relevé août.txt"),
        ("cp852", "Příloha č. 2.txt"),
    ],
)
def test_names_in_the_encoding_of_a_region(tmp_path, monkeypatch, encoding, name):
    data = _packed(tmp_path, [name, "plain.txt"], encoding)
    monkeypatch.setattr(zip_names, "computer_encoding", lambda: None)
    found = _read(tmp_path)
    assert "encoding set to" in found["note"] and encoding in found["note"]
    assert name[:5] in found["note"]
    # A name can be given as the note or the list shows it.
    listed = found["text"].partition("CONTENT ---\n")[2].partition("\t")[0]
    assert file_inside(data, listed) == file_inside(data, name) == b"content 0"
    extract_inside(tmp_path, "a.zip", name, "out/" + name, write_guard=str)
    assert (tmp_path / "out" / name).read_bytes() == b"content 0"

    assert f"{name}\t9 bytes" in _read(tmp_path, encoding=encoding)["text"]

    monkeypatch.setattr(zip_names, "computer_encoding", lambda: encoding)
    found = _read(tmp_path)
    assert f"{name}\t9 bytes" in found["text"]
    assert "the one this computer uses" in found["note"]


def test_a_computer_of_another_region_does_not_read_them_wrongly(tmp_path, monkeypatch):
    _packed(tmp_path, ["Τιμολόγιο Ιουλίου.txt"], "cp737")
    monkeypatch.setattr(zip_names, "computer_encoding", lambda: "cp850")
    found = _read(tmp_path)
    assert "cp737 (Greek): 'Τιμολόγιο'" in found["note"]
    assert "this computer uses" not in found["note"]
