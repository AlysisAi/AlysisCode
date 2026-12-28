"""Writing a file anew keeps the way it was saved, as far as its bytes tell it."""

from __future__ import annotations

import codecs
import hashlib
from dataclasses import asdict

import pytest

from alysis_code.interrupted_writes import touched_files
from alysis_code.tools.fs import fs_read, fs_write, prepare_fs_write

OLD, NEW = "Όνομα;Größe\r\nΆννα;3\r\n", "Όνομα;Größe\r\nΝίκος;日本 😀\r\n"


@pytest.mark.parametrize(
    ("mark", "codec"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ],
)
@pytest.mark.parametrize("given", [NEW, "\ufeff" + NEW], ids=["plain", "with the mark"])
def test_a_marked_file_stays_in_its_encoding(tmp_path, mark, codec, given) -> None:
    path = tmp_path / "πελάτες.csv"
    path.write_bytes(mark + OLD.encode(codec))
    prepared = prepare_fs_write(root=tmp_path, path=path.name, content=given)
    result = fs_write(root=tmp_path, path=path.name, content=given)
    assert path.read_bytes() == mark + NEW.encode(codec)
    assert "Saved as UTF-" in result["encoding_note"]
    assert fs_read(root=tmp_path, path=path.name)["content"].removeprefix("\ufeff") == NEW
    # What is noted before the write, to take an interrupted one back, are the same bytes.
    [noted] = touched_files("fs_write_prepared", asdict(prepared))
    assert noted.after == hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_file_in_an_older_encoding_becomes_utf8_and_the_result_says_so(tmp_path) -> None:
    path = tmp_path / "τιμές.csv"
    path.write_bytes("Όνομα;3\r\n".encode("cp1253"))
    result = fs_write(root=tmp_path, path=path.name, content=NEW)
    assert path.read_bytes() == NEW.encode("utf-8")
    assert "was not UTF-8 before" in result["encoding_note"]


@pytest.mark.parametrize("before", [None, b"", OLD.encode("utf-8")])
def test_other_files_are_plain_utf8_without_a_note(tmp_path, before) -> None:
    path = tmp_path / "νέο.csv"
    if before is not None:
        path.write_bytes(before)
    result = fs_write(root=tmp_path, path=path.name, content=NEW)
    assert path.read_bytes() == NEW.encode("utf-8")
    assert "encoding_note" not in result and result["created"] is (before is None)
