"""A formula finds its sheet although the name holds something nobody can see."""

from __future__ import annotations

import hashlib
import json

import pytest
from openpyxl import Workbook, load_workbook

from alysis_code.office.operations import run_operation
from alysis_code.unicode_text import name_meant

NAMES = [
    ("Febbraio", "F\u200b\u200bebbraio"),
    ("Έσοδα 2026", "Έσοδα\u2060 2026"),
    ("Relevé d’août", "Relevé d'août"),
    ("می\u200cخواهم", "میخواهم"),
    ("2020–2021", "2020-2021"),
]


def _quoted(name):
    return "'" + name.replace("'", "''") + "'"


def _run(folder, **arguments):
    return run_operation(folder, arguments, read_guard=str, write_guard=str)


def _reference(formula):
    return formula.removeprefix("=SUM(").removesuffix("!A1:A2)").strip("'")


@pytest.mark.parametrize(("name", "given"), NAMES)
def test_a_new_workbook_and_a_change_take_the_sheet_that_is_meant(tmp_path, name, given):
    formula = {"formula": f"=SUM({_quoted(given)}!A1:A2)"}
    sheets = [{"name": name, "rows": [[1], [2]]}, {"name": "Σ", "rows": [[formula]]}]
    _run(
        tmp_path,
        action="create",
        format="xlsx",
        spec=json.dumps({"sheets": sheets}),
        output="a.xlsx",
    )
    assert _reference(load_workbook(tmp_path / "a.xlsx")["Σ"]["A1"].value) == name

    digest = hashlib.sha256((tmp_path / "a.xlsx").read_bytes()).hexdigest()
    changes = [
        {"sheet": "Σ", "cell": "B1", **formula},
        {"add_sheet": {"name": "Νέο", "rows": [[formula]]}},
    ]
    spec = json.dumps({"expected_source_sha256": digest, "changes": changes})
    _run(tmp_path, action="edit", source="a.xlsx", spec=spec, output="b.xlsx")
    book = load_workbook(tmp_path / "b.xlsx")
    assert _reference(book["Σ"]["B1"].value) == _reference(book["Νέο"]["A1"].value) == name


def test_a_sheet_that_is_not_there_is_shown_beside_those_that_are(tmp_path):
    book = Workbook()
    book.active.title = "Φεβρουάριος"
    book.save(tmp_path / "a.xlsx")
    digest = hashlib.sha256((tmp_path / "a.xlsx").read_bytes()).hexdigest()
    changes = [{"sheet": "Φεβρουάριος", "cell": "B1", "formula": "=Μάρ\u200bτιος!A1"}]
    spec = json.dumps({"expected_source_sha256": digest, "changes": changes})
    with pytest.raises(ValueError, match=r"missing sheet: 'Μάρ\\u200bτιος'.*has: 'Φεβρουάριος'"):
        _run(tmp_path, action="edit", source="a.xlsx", spec=spec, output="b.xlsx")


@pytest.mark.parametrize(
    ("given", "names", "meant"),
    [
        ("می\u200cخواهم", ["میخواهم", "می\u200cخواهم"], "می\u200cخواهم"),
        ("FEBBRAIO", ["Febbraio", "F\u200bebbraio"], "Febbraio"),
        ("a\u200bb", ["ab", "a\u2060b"], None),
        ("Marzo", ["Febbraio"], None),
    ],
)
def test_the_exact_name_wins_and_none_is_guessed(given, names, meant):
    assert name_meant(given, names) == meant


def test_reading_takes_the_sheet_that_is_meant_too(tmp_path):
    book = Workbook()
    book.active.title = "Février – d’été"
    book.active.append([1])
    book.create_sheet("B")
    book.save(tmp_path / "a.xlsx")
    found = _run(tmp_path, action="inspect", source="a.xlsx", cells="F\u200bévrier - d'été!A1:B2")
    assert (found["sheet"], found["rows"]) == ("Février – d’été", [{"row": 1, "A": 1}])
