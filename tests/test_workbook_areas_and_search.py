"""Several areas of a workbook in one read, and looking for words, numbers and errors in it."""

from __future__ import annotations

import pytest
import xlsxwriter

from alysis_code.office import cell_reading
from alysis_code.office.operations import run_operation


@pytest.fixture
def book(tmp_path):
    with xlsxwriter.Workbook(tmp_path / "Έξοδα.xlsx") as book:
        first = book.add_worksheet("Gennaio")
        first.write_column("A1", ["Affitto", "Luce, gas", "l’été"])
        first.write_column("B1", [900, 85.5, 3])
        other = book.add_worksheet("Totale, per voce")
        other.write("A1", "Σύνολο ενοικίου")
        other.write_formula("B1", "=Gennaio!B1", None, 900)
        other.write_formula("B2", "=Gennaio!B9/0", None, "#DIV/0!")
        other.write_formula("B3", "=SUM(#REF!)", None, "#REF!")
        third = book.add_worksheet("東京's")
        third.write_column("A1", [f"行 {number}" for number in range(1, 41)])
    return tmp_path


def _inspect(folder, **arguments):
    return run_operation(
        folder,
        {"action": "inspect", "source": "Έξοδα.xlsx", **arguments},
        read_guard=str,
        write_guard=str,
    )


@pytest.mark.parametrize(
    ("cells", "places"),
    [
        ("Gennaio!A1:B1,'Totale, per voce'!A1", ["Gennaio A1 B1", "Totale, per voce A1"]),
        ("Gennaio!A1; Totale, per voce!B1:B2", ["Gennaio A1", "Totale, per voce B1 B2"]),
        ("Gennaio!A1:A2,B3", ["Gennaio A1 A2", "Gennaio B3"]),
        ("'東京''s'!A2:A3,A5;Gennaio!B1;", ["東京's A2 A3", "東京's A5", "Gennaio B1"]),
        ("Totale, per voce;Gennaio!1:1", ["Totale, per voce A1 B1 B2 B3", "Gennaio A1 B1"]),
    ],
)
def test_several_areas_come_in_one_answer(book, cells, places):
    found = _inspect(book, cells=cells)["areas"]
    assert [
        " ".join(
            [part["sheet"]]
            + [f"{column}{row['row']}" for row in part["rows"] for column in row if column != "row"]
        )
        for part in found
    ] == places


def test_one_area_is_answered_as_before(book):
    found = _inspect(book, cells="Totale, per voce!A1:A9")
    assert (found["sheet"], found["rows"]) == (
        "Totale, per voce",
        [{"row": 1, "A": "Σύνολο ενοικίου"}],
    )


def test_the_size_counts_for_all_areas_and_the_rest_can_be_read_on(book, monkeypatch):
    monkeypatch.setattr(cell_reading, "MAX_PART_JSON", 250)
    cells, rows, calls = "東京's!A1:A30;東京's!A31:A40;Totale, per voce!A1:B3", [], 0
    while cells:
        found = _inspect(book, cells=cells)
        for part in found.get("areas", [found]):
            rows += [(part["sheet"], row["row"]) for row in part["rows"]]
        cells, calls = found.get("next_cells"), calls + 1
    assert rows == [("東京's", n) for n in range(1, 41)] + [
        ("Totale, per voce", n) for n in (1, 2, 3)
    ]
    assert 3 < calls < 12


def test_too_many_areas_are_refused(book):
    with pytest.raises(ValueError, match="at most 50 areas"):
        _inspect(book, cells=";".join(["Gennaio!A1"] * 51))


@pytest.mark.parametrize(
    ("find", "cells", "places", "matched"),
    [
        (
            "#REF!,#VALUE!,#DIV/0!",
            None,
            ["Totale, per voce!B2", "Totale, per voce!B3"],
            "one of the listed words",
        ),
        ("συνολο", None, ["Totale, per voce!A1"], "without accents"),
        ("gennaıo!b1", None, ["Totale, per voce!B1"], "without accents"),
        ("L'ÉTÉ", None, ["Gennaio!A3"], "as written"),
        ("85.5", None, ["Gennaio!B2"], "as written"),
        ("gennaio!b1", None, ["Totale, per voce!B1"], "as written"),
        ("行 40", "東京's!A1:A39", [], "nothing"),
        ("行 40", "Gennaio;東京's!A30:A40", ["東京's!A40"], "as written"),
    ],
)
def test_cells_are_found_by_what_they_hold(book, find, cells, places, matched):
    found = _inspect(book, find=find, **({"cells": cells} if cells else {}))
    assert ([cell["cell"] for cell in found["found"]], found["matched"]) == (places, matched)
    assert found["to_change_cells"]


def test_a_search_says_what_it_could_not_see(tmp_path):
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["=1/0", *["ναι"] * 150])
    book.save(tmp_path / "Έξοδα.xlsx")
    found = _inspect(tmp_path, find="#DIV/0!")
    assert (found["found"], found["formulas_without_a_saved_result"]) == ([], 1)
    found = _inspect(tmp_path, find="ναι")
    assert (len(found["found"]), found["more_cells_with_matches"]) == (100, 50)
