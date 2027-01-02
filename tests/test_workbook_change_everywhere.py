"""One change for every place in a workbook: "Müller is called Meier now, change it everywhere"."""

from __future__ import annotations

import hashlib
import json

import pytest
import xlsxwriter
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from alysis_code.office.operations import run_operation


@pytest.fixture
def book(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "Κρατήσεις"
    sheet.append(["Όνομα", "Έτος", "Ποσό"])
    sheet.append(["Müller, Eva", 2026, 80])
    sheet.append(["Müllerin & Müller", 2026, 95])
    sheet["A2"].font = Font(bold=True)
    sheet["C5"] = '=SUMIF(A2:A3,"Müller, Eva",C2:C3)'
    notes = book.create_sheet("Σημειώσεις")
    notes["B7"] = "Der Schlüssel liegt bei Müller."
    book.save(tmp_path / "λίστα.xlsx")
    return tmp_path


def _edit(folder, changes):
    digest = hashlib.sha256((folder / "λίστα.xlsx").read_bytes()).hexdigest()
    spec = json.dumps({"expected_source_sha256": digest, "changes": changes})
    arguments = {"action": "edit", "source": "λίστα.xlsx", "spec": spec, "output": "νέο.xlsx"}
    return run_operation(folder, arguments, read_guard=str, write_guard=str)


def test_every_sheet_changes_and_what_was_left_is_named(book):
    result = _edit(book, [{"find": "Müller", "replace": "Meier"}])
    new = load_workbook(book / "νέο.xlsx")
    assert [new["Κρατήσεις"][cell].value for cell in ("A2", "A3")] == [
        "Meier, Eva",
        "Müllerin & Meier",
    ]
    assert new["Κρατήσεις"]["A2"].font.bold
    assert new["Σημειώσεις"]["B7"].value == "Der Schlüssel liegt bei Meier."
    assert result["details"]["replaced_everywhere"] == [
        {
            "find": "Müller",
            "cells": 3,
            "formulas_left_as_they_are": ["Κρατήσεις!C5"],
            "left_inside_longer_words": 1,
        }
    ]


def test_it_goes_with_other_changes_and_keeps_to_one_sheet(book):
    _edit(
        book,
        [
            {"find": "Müller", "replace": "Meier", "sheet": "Κρατήσεις"},
            {"sheet": "Κρατήσεις", "cell": "A2", "value": "Meier-Schmidt, Eva"},
        ],
    )
    new = load_workbook(book / "νέο.xlsx")
    assert new["Κρατήσεις"]["A2"].value == "Meier-Schmidt, Eva"
    assert "Müller" in new["Σημειώσεις"]["B7"].value


def test_a_cell_with_a_bold_word_keeps_it_bold(tmp_path):
    with xlsxwriter.Workbook(tmp_path / "λίστα.xlsx") as made:
        bold = made.add_format({"bold": True})
        made.add_worksheet("Φ").write_rich_string("B7", "Bei ", bold, "Müller", " klingeln")
    result = _edit(tmp_path, [{"find": "Müller", "replace": "Meier"}])
    assert load_workbook(tmp_path / "νέο.xlsx")["Φ"]["B7"].value == "Bei Meier klingeln"
    book = load_workbook(tmp_path / "νέο.xlsx", rich_text=True)
    assert [
        (str(piece), bool(getattr(getattr(piece, "font", None), "b", False)))
        for piece in book["Φ"]["B7"].value
    ] == [("Bei ", False), ("Meier", True), (" klingeln", False)]
    [change] = result["details"]["replaced_everywhere"]
    assert change == {"find": "Müller", "cells": 1}
    assert "looks_lost" not in result["details"]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"find": "2026", "replace": "2027"}, "No text cell.*Κρατήσεις!B2"),
        ({"find": "Müller", "replace": "Meier", "sheet": "Φύλλο9"}, "Sheets: Κρατήσεις"),
        ({"find": "Müller"}, "takes find and replace"),
    ],
)
def test_what_cannot_be_changed_says_why(book, change, why):
    with pytest.raises(ValueError, match=why):
        _edit(book, [change])
    assert not (book / "νέο.xlsx").exists()
