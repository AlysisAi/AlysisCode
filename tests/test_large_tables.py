"""Tables with very many rows are read, searched and calculated in full, or it is said what is left."""

from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook

from alysis_code.documents import formats, reading
from alysis_code.documents.finding import look_for
from alysis_code.office import __main__ as native
from alysis_code.office.operations import run_operation

ROWS = 3000


def _run(root: Path, **arguments) -> dict:
    return run_operation(
        root.resolve(), arguments, read_guard=lambda _p: None, write_guard=lambda _p: None
    )


def _workbook(path: Path, rows: int = ROWS, *, formulas: bool = False) -> None:
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Πωλήσεις")
    sheet.append(["Αριθμός", "Ποσό"])
    for number in range(1, rows + 1):
        sheet.append([f"Α{number:06d}", "=1+1" if formulas else number / 100])
    book.save(path)


@pytest.fixture
def small_limits(monkeypatch):
    """The limits for opening a file as a whole, so small that the test workbook is beyond them."""
    monkeypatch.setattr(native, "MAX_PART", 20_000)
    monkeypatch.setattr(native, "MAX_EXPANDED", 40_000)


def test_a_sheet_beyond_the_limits_for_a_whole_file_is_calculated_from_all_of_its_rows(
    tmp_path, small_limits
):
    _workbook(tmp_path / "sales.xlsx")
    seen = _run(tmp_path, action="inspect", source="sales.xlsx")["content"]
    assert seen["sheets"][0]["rows"] == ROWS + 1 and seen["editable"] is False
    assert "Nothing is wrong with the file" in seen["edit_blockers"][0]
    saved = _run(
        tmp_path, action="inspect", source="sales.xlsx", cells="Πωλήσεις", output="sales.csv"
    )
    assert saved["csv_rows"] == ROWS + 1
    with (tmp_path / "sales.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))[1:]
    assert len(rows) == ROWS and rows[-1][0] == f"Α{ROWS:06d}"
    assert sum(round(float(amount) * 100) for _number, amount in rows) == ROWS * (ROWS + 1) // 2
    last = _run(tmp_path, action="inspect", source="sales.xlsx", cells=f"A{ROWS + 1}:B{ROWS + 1}")
    assert last["rows"] == [{"row": ROWS + 1, "A": f"Α{ROWS:06d}", "B": ROWS / 100}]


def test_what_is_held_as_a_whole_keeps_its_limit(tmp_path, small_limits):
    _workbook(tmp_path / "a.xlsx", 3)
    with zipfile.ZipFile(tmp_path / "a.xlsx", "a", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/sharedStrings2.xml", "x" * 50_000)
    with pytest.raises(ValueError, match="too large to open here"):
        _run(tmp_path, action="inspect", source="a.xlsx", cells="A1:B2")


@pytest.mark.parametrize("word", ["<!DOCTYPE x>", "<!entity y>"])
def test_entities_are_found_anywhere_in_a_long_sheet(tmp_path, small_limits, word):
    _workbook(tmp_path / "a.xlsx", 3)
    with zipfile.ZipFile(tmp_path / "a.xlsx", "a", zipfile.ZIP_DEFLATED) as archive:
        # Across the border of two pieces of the reading.
        archive.writestr("xl/worksheets/sheet9.xml", " " * (1024 * 1024 - 4) + word)
    with pytest.raises(ValueError, match="entities"):
        _run(tmp_path, action="inspect", source="a.xlsx", cells="A1:B2")


def test_formulas_are_still_told_from_values(tmp_path):
    _workbook(tmp_path / "a.xlsx", 2, formulas=True)
    rows = _run(tmp_path, action="inspect", source="a.xlsx", cells="A2:B2")["rows"]
    assert rows[0]["B"]["formula"] == "=1+1"
    saved = _run(tmp_path, action="inspect", source="a.xlsx", cells="A1:B3", output="a.csv")
    assert saved["formulas_without_a_saved_result"] == 2


@pytest.mark.parametrize("name", ["sales.xlsx", "sales.csv"])
def test_a_part_of_a_long_table_says_that_it_goes_on_and_a_search_covers_the_rest(
    tmp_path, monkeypatch, name
):
    monkeypatch.setattr(reading, "READ_CHARACTERS", 1000)
    if name.endswith(".xlsx"):
        _workbook(tmp_path / name)
    else:
        lines = ["Αριθμός,Ποσό", *(f"Α{n:06d},{n / 100}" for n in range(1, ROWS + 1))]
        (tmp_path / name).write_text("\n".join(lines), encoding="utf-8")
    first = _run(tmp_path, action="read", source=name)
    assert first["next_offset"] and "goes on after this part" in first["not_the_end"]
    if name.endswith(".xlsx"):
        assert "characters" not in first  # it wasn't read to its end, so its length isn't known
        assert ".csv" in first["note"]
    else:
        assert first["lines"] == ROWS + 1
    after = _run(tmp_path, action="read", source=name, offset=first["next_offset"])
    assert after["next_offset"] > first["next_offset"]
    found = _run(tmp_path, action="read", source=name, find=f"α{ROWS:06d}")
    assert found["lines_with_matches"] == 1 and f"Α{ROWS:06d}" in found["passages"]


def test_a_search_says_what_it_did_not_cover_and_how_many_places_it_shows(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("word\n" * 100 + "last", encoding="utf-8")
    found = _run(tmp_path, action="read", source="a.txt", find="word")
    assert (found["lines_with_matches"], found["passages_shown"]) == (100, 40)
    monkeypatch.setattr(formats, "MAX_CHARACTERS", 200)
    found = _run(tmp_path, action="read", source="a.txt", find="last")
    assert found["matched"] == "nothing" and "can't be read here" in found["guidance"]
    assert "characters" not in found


def test_the_quick_look_misses_nothing_the_close_one_finds():
    lines = ["Οδός ΑΘΗΝΑΣ 5", "cafe\u0301 au\u200b lait", "STRASSE", "İzmir", "ﬁnal", "２０２５"]
    for wanted, line in (
        ("αθηνας", 0),
        ("αθηνάς οδος", 0),
        ("café au lait", 1),
        ("straße", 2),
        ("izmir", 3),
        ("final", 4),
        ("2025", 5),
        ("Αθήνας, Σπάρτης", 0),
    ):
        assert [number for number, _place in look_for(lines, wanted)[1]] == [line], wanted


def test_too_many_rows_for_a_new_workbook_names_the_way_that_works(tmp_path):
    _workbook(tmp_path / "long.xlsx", 10_050)
    spec = {"sheets": [{"name": "All", "rows_from": {"source": "long.xlsx", "cells": "A:B"}}]}
    (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(ValueError, match="output"):
        _run(tmp_path, action="create", format="xlsx", spec="spec.json", output="new.xlsx")
