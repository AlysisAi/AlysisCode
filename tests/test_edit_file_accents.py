"""fs_edit in files that store accented letters as a letter and an accent, as a Mac often does."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from alysis_code.tools.fs import FsError, fs_edit

LINES = ["Café crème 3 €", "Καφές ελληνικός", "Tiếng Việt", "한국어 메뉴"]


def _nfd(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def _file(root: Path, text: str) -> Path:
    path = root / "menu.txt"
    path.write_bytes(text.encode("utf-8"))
    return path


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


@pytest.mark.parametrize("line", LINES)
def test_a_line_is_found_however_its_letters_are_stored(tmp_path: Path, line: str) -> None:
    other = "Übrig\n"
    path = _file(tmp_path, _nfd(f"{line}\n{other}"))

    fs_edit(
        root=tmp_path,
        path="menu.txt",
        edits=[{"op": "replace_exact", "target": line, "replacement": f"{line} à neuf"}],
    )

    assert _text(path) == _nfd(f"{line} à neuf\n{other}")


@pytest.mark.parametrize("line", LINES)
def test_the_other_way_round_works_too(tmp_path: Path, line: str) -> None:
    path = _file(tmp_path, f"{line}\n")

    fs_edit(
        root=tmp_path,
        path="menu.txt",
        edits=[{"op": "insert_after_exact", "target": _nfd(line), "content": _nfd(" é")}],
    )

    assert _text(path) == f"{line} é\n"


def test_line_edits_keep_the_files_form_and_accept_the_old_text(tmp_path: Path) -> None:
    path = _file(tmp_path, _nfd("Café\nThé\n"))

    fs_edit(
        root=tmp_path,
        path="menu.txt",
        edits=[
            {
                "op": "replace_lines",
                "start_line": 1,
                "end_line": 1,
                "expected_old": "Café",
                "replacement": "Café glacé",
            },
            {"op": "insert_after_line", "line": 2, "content": "Bière\n"},
            {"op": "append", "content": "Crêpe\n"},
        ],
    )

    assert _text(path) == _nfd("Café glacé\nThé\nBière\nCrêpe\n")


def test_a_file_with_both_forms_changes_only_the_line_that_was_meant(tmp_path: Path) -> None:
    path = _file(tmp_path, "Café\n" + _nfd("Thé vert") + "\n")

    fs_edit(
        root=tmp_path,
        path="menu.txt",
        edits=[{"op": "replace_exact", "target": "Thé vert", "replacement": "Thé noir"}],
    )

    assert _text(path) == "Café\n" + _nfd("Thé noir") + "\n"


def test_text_given_exactly_as_stored_is_replaced_as_given(tmp_path: Path) -> None:
    path = _file(tmp_path, _nfd("Café") + "\n")

    fs_edit(
        root=tmp_path,
        path="menu.txt",
        edits=[{"op": "replace_exact", "target": _nfd("Café"), "replacement": "Café"}],
    )

    assert _text(path) == "Café\n"


def test_letters_that_only_look_alike_are_still_different(tmp_path: Path) -> None:
    path = _file(tmp_path, _nfd("Cafè") + "\n")

    with pytest.raises(FsError, match="matched 0 times"):
        fs_edit(
            root=tmp_path,
            path="menu.txt",
            edits=[{"op": "replace_exact", "target": "Café", "replacement": "Tea"}],
        )

    assert _text(path) == _nfd("Cafè") + "\n"
