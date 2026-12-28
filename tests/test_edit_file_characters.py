"""fs_edit in texts with no-break spaces, curly quotes and dashes, which models write plainly."""

from __future__ import annotations

import time
import unicodedata
from pathlib import Path

import pytest

from alysis_code.tools.fs import FsError, fs_edit

# (what the file has, what the model takes it for, the new text, what the file then has)
CASES = {
    "French spaces": (
        "- Fraise\u00a0: 3,80\u202f€",
        "- Fraise : 3,80 €",
        "- Fraise : 4,20 € la boule",
        "- Fraise\u00a0: 4,20\u202f€ la boule",
    ),
    "French sentence": (
        "Bienvenue à tous\u202f!",
        "Bienvenue à tous !",
        "Bienvenue à toutes et à tous !",
        "Bienvenue à toutes et à tous\u202f!",
    ),
    "apostrophe": ("Carte d’été", "Carte d'été", "Carte d'été 2027", "Carte d’été 2027"),
    "German quotes": ("Er rief „Halt“.", 'Er rief "Halt".', 'Sie rief "Halt".', "Sie rief „Halt“."),
    "Greek dash": ("Δευτέρα – Πέμπτη", "Δευτέρα - Πέμπτη", "Τρίτη - Πέμπτη", "Τρίτη – Πέμπτη"),
    "Japanese space": ("価格\u3000100円", "価格 100円", "価格 200円", "価格\u3000200円"),
    "minus": ("t = \u22125 °C", "t = -5 °C", "t = -6 °C", "t = \u22126 °C"),
}


def _file(root: Path, text: str) -> Path:
    path = root / "text.txt"
    path.write_bytes(text.encode("utf-8"))
    return path


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _edit(root: Path, **edit: object) -> None:
    fs_edit(root=root, path="text.txt", edits=[edit])


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_the_text_is_found_and_keeps_its_characters(
    tmp_path: Path, case: tuple[str, str, str, str], newline: str
) -> None:
    stored, read, wanted, after = case
    path = _file(tmp_path, f"a{newline}{stored}{newline}b{newline}")

    _edit(tmp_path, op="replace_exact", target=read, replacement=wanted)

    assert _text(path) == f"a{newline}{after}{newline}b{newline}"


@pytest.mark.parametrize("case", CASES.values(), ids=CASES)
@pytest.mark.parametrize(("ends", "given"), [("\n", ""), ("\n", "\n"), ("", "\n"), ("", "")])
def test_lines_named_by_number_keep_their_characters(
    tmp_path: Path, case: tuple[str, str, str, str], ends: str, given: str
) -> None:
    stored, read, wanted, after = case
    path = _file(tmp_path, f"a\n{stored}{ends}")

    _edit(
        tmp_path,
        op="replace_lines",
        start_line=2,
        end_line=2,
        expected_old=read + given,
        replacement=wanted,
    )

    assert _text(path) == f"a\n{after}{ends}"


def test_text_beside_a_place_is_put_in(tmp_path: Path) -> None:
    path = _file(tmp_path, "Prix\u00a0: 3\u202f€\n")

    _edit(tmp_path, op="insert_after_exact", target="Prix : 3 €", content=" (été)")

    assert _text(path) == "Prix\u00a0: 3\u202f€ (été)\n"


def test_accents_and_spaces_can_both_differ(tmp_path: Path) -> None:
    stored = unicodedata.normalize("NFD", "Crème brûlée\u00a0: 6\u202f€\n")
    path = _file(tmp_path, stored)

    _edit(
        tmp_path,
        op="replace_exact",
        target="Crème brûlée : 6 €",
        replacement="Crème brûlée : 7 €",
    )

    assert _text(path) == stored.replace("6", "7")


def test_what_is_there_as_given_counts_alone(tmp_path: Path) -> None:
    path = _file(tmp_path, "3\u00a0€\n3 €\n")

    _edit(tmp_path, op="replace_exact", target="3 €", replacement="4 €")
    assert _text(path) == "3\u00a0€\n4 €\n"

    # So the kind of space can still be changed itself.
    _edit(tmp_path, op="replace_exact", target="3\u00a0€", replacement="3 €")
    assert _text(path) == "3 €\n4 €\n"


def test_places_that_differ_are_not_changed_together(tmp_path: Path) -> None:
    path = _file(tmp_path, "3\u00a0€\n3\u202f€\n")

    with pytest.raises(FsError, match="differ in their kind of space"):
        _edit(
            tmp_path,
            op="replace_exact",
            target="3 €",
            replacement="4 €",
            expected_match_count=2,
        )

    assert _text(path) == "3\u00a0€\n3\u202f€\n"


def test_the_number_of_places_still_counts(tmp_path: Path) -> None:
    path = _file(tmp_path, "3\u00a0€\n3\u00a0€\n")

    with pytest.raises(FsError, match="matched 2 times"):
        _edit(tmp_path, op="replace_exact", target="3 €", replacement="4 €")
    _edit(tmp_path, op="replace_exact", target="3 €", replacement="4 €", expected_match_count=2)

    assert _text(path) == "4\u00a0€\n4\u00a0€\n"


def test_other_text_is_still_not_found(tmp_path: Path) -> None:
    _file(tmp_path, "3\u00a0€\n")

    with pytest.raises(FsError, match="matched 0 times"):
        _edit(tmp_path, op="replace_exact", target="3€", replacement="4€")
    with pytest.raises(FsError, match="did not match expected_old"):
        _edit(
            tmp_path,
            op="replace_lines",
            start_line=1,
            end_line=1,
            expected_old="4 €",
            replacement="5 €",
        )


def test_a_long_text_takes_no_noticeable_time(tmp_path: Path) -> None:
    long = "".join(f"Ligne {n}\u00a0: d’abord le {n % 7} mai, puis rien.\n" for n in range(6000))
    path = _file(tmp_path, long)
    read = long.replace("\u00a0", " ").replace("’", "'")

    started = time.monotonic()
    _edit(tmp_path, op="replace_exact", target=read, replacement=read.replace("mai", "juin"))

    assert _text(path) == long.replace("mai", "juin")
    assert time.monotonic() - started < 20
