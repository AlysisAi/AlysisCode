"""A cell written a1 is A1, and a formula works without characters that nobody can see."""

from __future__ import annotations

import hashlib
import json

import pytest
from openpyxl import Workbook, load_workbook

from alysis_code.office.operations import run_operation
from alysis_code.office.request_spelling import formula, respelled


def _run(folder, **arguments):
    return run_operation(folder, arguments, read_guard=str, write_guard=str)


def _create(folder, sheet):
    spec = json.dumps({"sheets": [{"name": "Έσοδα", **sheet}]})
    _run(folder, action="create", format="xlsx", spec=spec, output="new.xlsx")
    return load_workbook(folder / "new.xlsx")["Έσοδα"]


def _edit(folder, changes):
    book = Workbook()
    book.active.title = "Έσοδα"
    for row in (["Ποσό", None], [2, None], [3, None], [4, None]):
        book.active.append(row)
    book.active["A2"].number_format = "0.00"
    book.save(folder / "own.xlsx")
    digest = hashlib.sha256((folder / "own.xlsx").read_bytes()).hexdigest()
    spec = {"expected_source_sha256": digest, "changes": changes}
    result = _run(
        folder, action="edit", source="own.xlsx", spec=json.dumps(spec), output="out.xlsx"
    )
    return load_workbook(folder / "out.xlsx")["Έσοδα"], result


def test_a_new_workbook_takes_its_places_in_small_letters(tmp_path):
    sheet = _create(
        tmp_path,
        {
            "rows": [["Όνομα", "Ποσό"], ["α", 1], ["β", 2]],
            "cells": {"d2:d3": {"formula": "=B2*2"}, "$e$1": "Τέλος"},
            "tables": [{"range": "a1:b3", "name": "Ποσά"}],
            "freeze_panes": "a2",
            "page_setup": {"print_area": "a1:e3"},
        },
    )
    assert [sheet["D2"].value, sheet["D3"].value, sheet["E1"].value] == ["=B2*2", "=B3*2", "Τέλος"]
    assert sheet.tables["Ποσά"].ref == "A1:B3"
    assert sheet.freeze_panes == "A2"


def test_a_change_takes_its_places_in_small_letters(tmp_path):
    changes = [
        {"sheet": "Έσοδα", "cell": "b2", "value": 7, "format_like": "a2"},
        {"sheet": "Έσοδα", "range": "c2:c4", "formula": "=A2*2"},
    ]
    sheet, _ = _edit(tmp_path, changes)
    assert (sheet["B2"].value, sheet["B2"].number_format) == (7, "0.00")
    assert [sheet[f"C{row}"].value for row in (2, 3, 4)] == ["=A2*2", "=A3*2", "=A4*2"]


def test_one_cell_in_both_spellings_is_still_named_twice(tmp_path):
    changes = [{"sheet": "Έσοδα", "cell": cell, "value": cell} for cell in ("b2", "B2")]
    with pytest.raises(ValueError, match="B2"):
        _edit(tmp_path, changes)
    with pytest.raises(ValueError, match="B2 twice"):
        _create(tmp_path, {"rows": [], "cells": {"b2": 1, "B2": 2}})


def test_a_filled_range_moves_along_although_its_formula_held_something_invisible(tmp_path):
    hidden = "=SU\u200bM(A\u200b2:A\u20603)*$A$\ufeff2"
    sheet, result = _edit(tmp_path, [{"sheet": "Έσοδα", "range": "C2:C3", "formula": hidden}])
    assert [sheet["C2"].value, sheet["C3"].value] == ["=SUM(A2:A3)*$A$2", "=SUM(A3:A4)*$A$2"]
    assert "#NAME?" not in json.dumps(result)


@pytest.mark.parametrize(
    "kept",
    [
        '=IF(A1="می\u200cخواهم",1,2)',
        "='می\u200cخواهم'!A1",
        "=می\u200cخواهم*2",
        "=می\u200cخواهم(A1)",
        "=SUM(A1:A3)",
        '="👩\u200d👧"&A1',
    ],
)
def test_texts_and_names_keep_the_characters_their_script_needs(kept):
    assert formula(kept) == kept


def test_only_places_are_respelled():
    rows = [["a1", {"value": "b2"}], ["c3:d4"]]
    request = {"name": "a1", "rows": rows, "merge_ranges": ["a1:c1"], "freeze_panes": 7}
    assert respelled(request) == {**request, "merge_ranges": ["A1:C1"]}


def test_a_refusal_names_the_field_it_does_not_know(tmp_path):
    with pytest.raises(ValueError, match="colour, sheet"):
        _run(tmp_path, action="read", source="a.xlsx", sheet="1", colour="red")
