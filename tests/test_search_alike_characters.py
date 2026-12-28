"""A search finds text with no-break spaces, curly quotes and dashes, typed with plain ones."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from alysis_code.tools import search as search_module
from alysis_code.tools.search import search_rg

TEXT = (
    "Fraise\u00a0: 3,80\u202f€\nCarte d’été (1)\n„Halt“ rief er\nΔευτέρα – Πέμπτη\nt = \u22125 °C\n"
)


@pytest.fixture(params=["ripgrep", "python"])
def folder(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch) -> Path:
    if request.param == "python":
        monkeypatch.setattr(search_module, "_rg_available", lambda: False)
    elif shutil.which("rg") is None:
        pytest.skip("needs ripgrep")
    (tmp_path / "text.txt").write_text(TEXT, encoding="utf-8")
    return tmp_path


def _lines(folder: Path, pattern: str, **options: bool) -> list[int]:
    found = search_rg(root=folder, pattern=pattern, **options)
    return sorted(match["line"] for match in found["matches"])


@pytest.mark.parametrize("literal", [True, False])
@pytest.mark.parametrize("case_sensitive", [True, False])
@pytest.mark.parametrize(
    ("asked", "line"),
    [
        ("Fraise : 3,80 €", 1),
        ("d'été", 2),
        ('"Halt" rief', 3),
        ("Δευτέρα - Πέμπτη", 4),
        ("t = -5", 5),
        ("Fraise\u00a0: 3,80\u202f€", 1),
    ],
)
def test_plain_characters_find_the_special_ones(
    folder: Path, asked: str, line: int, literal: bool, case_sensitive: bool
) -> None:
    assert _lines(folder, asked, literal=literal, case_sensitive=case_sensitive) == [line]


def test_literal_text_stays_literal(folder: Path) -> None:
    assert _lines(folder, "d'été (1)", literal=True) == [2]
    assert _lines(folder, "Fraise : 3.80", literal=True) == []
    assert _lines(folder, "Fraise : 3.80", literal=False) == [1]


def test_a_regex_keeps_its_meaning(folder: Path) -> None:
    assert _lines(folder, r"\d,\d+ €$") == [1]
    assert _lines(folder, r"d\'été \(\d\)") == [2]
    assert _lines(folder, r"t = \-\d") == [5]
    assert _lines(folder, r"Fraise *: *\d|rief {1,3}er") == [1, 3]
    # In a set "-" is a range and stays one.
    assert _lines(folder, r"[3-4],80") == [1]
    assert _lines(folder, r"(?x) \( \d \)") == [2]
