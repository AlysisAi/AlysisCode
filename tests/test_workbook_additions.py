"""An existing workbook gets sheets, charts, widths, print settings and new column titles."""

from __future__ import annotations

import hashlib
import io
import json
import posixpath
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from lxml import etree
from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.table import Table

from alysis_code.office import sheets
from alysis_code.office.__main__ import run
from alysis_code.office.operations import run_operation, written_result

CITIES = [("Αθήνα", 120.5), ("Πάτρα", 80), ("北京", 60)]


def _workbook(path: Path, *, kept_in_place: bool, table: bool = False) -> Path:
    """A person's workbook; a rule for colours makes every edit change it in place."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Πωλήσεις"
    for row in [("Πόλη", "Ευρώ"), *CITIES]:
        sheet.append(row)
    sheet["B7"] = "=SUM(B2:B4)"
    sheet["A2"].font = Font(name="Georgia", italic=True)
    sheet.column_dimensions.group("A", "C", hidden=False)
    sheet.column_dimensions["A"].width = 25
    if table:
        sheet.add_table(Table(displayName="Poleis", ref="A1:B4"))
    if kept_in_place:
        rule = CellIsRule(operator="lessThan", formula=["70"], fill=PatternFill(bgColor="FFC7CE"))
        sheet.conditional_formatting.add("B2:B4", rule)
    book.save(path)
    return path


def _edit(source: Path, *changes: dict, output: str = "out.xlsx") -> tuple[Path, dict]:
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    target = source.with_name(output)
    spec = {"expected_source_sha256": digest, "changes": list(changes)}
    result = sheets.edit(source, spec, target, source.parent)
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
    _whole(target)
    return target, result


def _whole(path: Path) -> None:
    """Every reference leads to a part, every part is described, and ids are used once."""
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names))
        types = etree.fromstring(archive.read("[Content_Types].xml"))
        described = {item.get("PartName") for item in types if item.get("PartName")}
        assert described == {
            "/" + name for name in names if "/" + name in described
        }  # nothing describes a part that is gone
        referred = set()
        for name in names:
            if not name.endswith(".rels"):
                continue
            folder = posixpath.dirname(posixpath.dirname(name))
            for relation in etree.fromstring(archive.read(name)):
                target = relation.get("Target")
                target = (
                    target[1:]
                    if target.startswith("/")
                    else posixpath.normpath(posixpath.join(folder, target))
                )
                assert target in names, (name, target)
                referred.add(target)
        content = {name for name in names if name.startswith("xl/") and "_rels" not in name}
        assert content <= referred
        for name in names:
            if name.startswith("xl/drawings/drawing"):
                root = etree.fromstring(archive.read(name))
                ids = [item.get("id") for item in root.iter("{*}cNvPr")]
                assert ids and len(ids) == len(set(ids))


def _charts(result: dict) -> dict[str, list]:
    return {
        sheet["name"]: [(chart["chart"], chart["anchor"]) for chart in sheet["charts"]]
        for sheet in result["sheets"]
    }


CHART = {
    "chart": "bar",
    "title": "Ανά πόλη",
    "categories": "A2:A4",
    "series": [{"name": "Ευρώ", "values": "B2:B4"}],
}


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_a_chart_is_added_beside_the_data_of_an_existing_sheet(tmp_path, kept_in_place):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=kept_in_place)
    # It shows a cell that the same edit changes, and comes on top of nothing.
    path, result = _edit(
        source,
        {"sheet": "Πωλήσεις", "charts": [CHART, {**CHART, "chart": "pie", "title": None}]},
        {"sheet": "Πωλήσεις", "cell": "B3", "value": 95},
    )
    assert _charts(result) == {"Πωλήσεις": [("bar", "D1"), ("pie", "D22")]}
    book = load_workbook(path)
    sheet = book["Πωλήσεις"]
    assert [row[1].value for row in sheet["A2:B4"]] == [120.5, 95, 60]
    assert sheet["A2"].font.name == "Georgia" and sheet["A2"].font.italic
    assert bool(sheet.conditional_formatting) is kept_in_place
    bar, pie = sheet._charts
    assert bar.series[0].val.numRef.f == "Πωλήσεις!$B$2:$B$4"
    assert [point.v for point in bar.series[0].val.numRef.numCache.pt] == [120.5, 95, 60]
    labels = pie.series[0].dLbls
    assert labels.showPercent and not (labels.showVal or labels.showCatName or labels.showSerName)

    # A second edit keeps them, puts another chart under them, and takes one away.
    path, result = _edit(
        path,
        {"sheet": "Πωλήσεις", "charts": [{**CHART, "chart": "line"}], "remove_charts": ["d1"]},
        output="again.xlsx",
    )
    assert _charts(result) == {"Πωλήσεις": [("pie", "D22"), ("line", "D43")]}
    path, result = _edit(
        path, {"sheet": "Πωλήσεις", "remove_charts": ["D22", "D43"]}, output="none.xlsx"
    )
    assert _charts(result) == {"Πωλήσεις": []}
    with zipfile.ZipFile(path) as archive:
        assert not [n for n in archive.namelist() if "chart" in n or "drawing" in n]


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_a_new_sheet_has_everything_a_created_one_can_have(tmp_path, kept_in_place):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=kept_in_place, table=True)
    path, result = _edit(
        source,
        {"sheet": "Πωλήσεις", "cell": "D1", "formula": "='Σύνοψη 2026'!B2*2"},
        {
            "add_sheet": {
                "name": "Σύνοψη 2026",
                "rows": [
                    ["Θέμα", "Τιμή"],
                    ["Σύνολο", {"formula": "=Πωλήσεις!B7", "format": {"number_format": "0.00 €"}}],
                    [
                        {"value": "Ημέρα", "format": {"bold": True, "fill": "#FFEE00"}},
                        {"value": "2026-12-25", "format": {"number_format": "dd/mm/yyyy"}},
                    ],
                ],
                "tables": [{"range": "A1:B3", "name": "Synopsi"}],
                "column_widths": [20, 16],
                "page_setup": {"print_area": "A1:B3"},
            }
        },
        {
            "sheet": "Σύνοψη 2026",
            "charts": [
                {
                    **CHART,
                    "categories": "Πωλήσεις!A2:A4",
                    "series": [{"name": "Ευρώ", "values": "'Πωλήσεις'!B2:B4"}],
                    "anchor": "E5",
                }
            ],
        },
    )
    assert _charts(result) == {"Πωλήσεις": [], "Σύνοψη 2026": [("bar", "E5")]}
    book = load_workbook(path)
    assert book.sheetnames == ["Πωλήσεις", "Σύνοψη 2026"]
    old, new = book.worksheets
    assert new["A1"].value == "Θέμα" and new["B2"].value == "=Πωλήσεις!B7"
    assert new["B2"].number_format == "0.00 €"
    assert new["A3"].font.bold and new["A3"].fill.fgColor.rgb == "FFFFEE00"
    assert str(new["B3"].value) == "2026-12-25 00:00:00"
    assert new.print_area == "'Σύνοψη 2026'!$A$1:$B$3"
    assert new.tables["Synopsi"].ref == "A1:B3" and old.tables["Poleis"].ref == "A1:B4"
    assert new.tables["Synopsi"].id != old.tables["Poleis"].id
    assert new.column_dimensions["A"].width == pytest.approx(20.7, abs=0.05)
    assert old["A2"].font.name == "Georgia" and old["D1"].value == "='Σύνοψη 2026'!B2*2"
    # Two selected sheets are a group: typing in one would change the other as well.
    assert sum(bool(sheet.sheet_view.tabSelected) for sheet in book.worksheets) <= 1


def test_only_a_new_sheet_is_set_up_to_print_its_chart_whole(tmp_path):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=True)
    ranged = {
        **CHART,
        "categories": "Πωλήσεις!A2:A4",
        "series": [{"name": "Ευρώ", "values": "Πωλήσεις!B2:B4"}],
    }
    path, _ = _edit(
        source,
        {"add_sheet": {"name": "Γράφημα"}},
        {"sheet": "Γράφημα", "charts": [ranged]},
        {"sheet": "Πωλήσεις", "charts": [CHART]},
    )
    old, new = load_workbook(path).worksheets
    assert new.page_setup.orientation == "landscape"
    assert (new.page_setup.fitToWidth, new.page_setup.fitToHeight) == (1, 0)
    assert old.page_setup.orientation is None and not old.sheet_properties.pageSetUpPr.fitToPage
    # The person can ask for it, also now that the workbook has charts.
    path, _ = _edit(
        path,
        {"sheet": "Πωλήσεις", "page_setup": {"orientation": "landscape", "fit_to_pages": [1, 1]}},
        output="print.xlsx",
    )
    old = load_workbook(path)["Πωλήσεις"]
    assert old.page_setup.orientation == "landscape" and old.sheet_properties.pageSetUpPr.fitToPage
    assert len(old._charts) == 1


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_widths_change_only_for_the_named_columns(tmp_path, kept_in_place):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=kept_in_place)
    path, _ = _edit(source, {"sheet": "Πωλήσεις", "column_widths": {"B": 40, "E:F": 9}})
    with zipfile.ZipFile(path) as archive:
        root = etree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    widths = {}
    for column in root.iter("{*}col"):
        for number in range(int(column.get("min")), int(column.get("max")) + 1):
            assert number not in widths
            widths[number] = round(float(column.get("width")), 1)
    assert widths == {1: 25, 2: 40.7, 3: 25, 5: 9.7, 6: 9.7}


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_a_table_column_is_renamed_with_its_header_cell(tmp_path, kept_in_place):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=kept_in_place, table=True)
    path, _ = _edit(source, {"sheet": "Πωλήσεις", "cell": "B1", "value": "Τζίρος (€)"})
    sheet = load_workbook(path)["Πωλήσεις"]
    names = [column.name for column in sheet.tables["Poleis"].tableColumns]
    assert names == ["Πόλη", "Τζίρος (€)"] and sheet["B1"].value == "Τζίρος (€)"
    for value in ("πόλη", "", 5):
        with pytest.raises(ValueError, match="title"):
            _edit(source, {"sheet": "Πωλήσεις", "cell": "B1", "value": value}, output="no.xlsx")


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_a_column_that_formulas_name_keeps_its_title(tmp_path, kept_in_place):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=kept_in_place, table=True)
    book = load_workbook(source)
    book.create_sheet("Άλλο")["A1"] = "=SUM(Poleis[Ευρώ])"
    book.save(source)
    with pytest.raises(ValueError, match="Formulas use the column 'Ευρώ'"):
        _edit(source, {"sheet": "Πωλήσεις", "cell": "B1", "value": "Τζίρος"})


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"add_sheet": {"name": "πωλήσεις"}}, "unique"),
        ({"add_sheet": {"name": "Νέο", "rows": [["=1"]], "charts": [CHART]}}, "another change"),
        (
            {"add_sheet": {"name": "Ν", "rows": [["a"], [1]], "tables": [{"range": "A1:A2", "name": "poleis"}]}},
            "another name",
        ),
        ({"sheet": "Λάθος", "charts": [CHART]}, "no worksheet named"),
        ({"sheet": "Πωλήσεις", "remove_charts": ["D1"]}, "has no charts"),
        ({"sheet": "Πωλήσεις", "column_widths": {"2": 10}}, "by letter"),
        ({"sheet": "Πωλήσεις", "column_widths": {"B": 0}}, "1 to 100"),
        (
            {"sheet": "Πωλήσεις", "charts": [{**CHART, "categories": ["α"], "series": [{"name": "β", "values": [1]}]}]},
            "cell ranges",
        ),
        (
            {"sheet": "Πωλήσεις", "charts": [{**CHART, "series": [{"name": "β", "values": "A2:A4"}]}]},
            "not a number",
        ),
    ],
)  # fmt: skip
def test_what_cannot_be_added_is_said_and_nothing_is_saved(tmp_path, change, said):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=False, table=True)
    with pytest.raises(ValueError, match=said):
        _edit(source, {"sheet": "Πωλήσεις", "cell": "A9", "value": 1}, change)
    assert [item.name for item in tmp_path.iterdir()] == ["a.xlsx"]


def test_a_new_sheet_can_take_rows_from_another_workbook(tmp_path):
    _workbook(tmp_path / "a.xlsx", kept_in_place=True)
    other = Workbook()
    other.active.append(["Κωδικός", "Τιμή"])
    other.active.append(["K-1", 4.5])
    other.save(tmp_path / "τιμές.xlsx")
    spec = {
        "expected_source_sha256": hashlib.sha256((tmp_path / "a.xlsx").read_bytes()).hexdigest(),
        "changes": [
            {
                "add_sheet": {
                    "name": "Τιμές",
                    "rows_from": {"source": "τιμές.xlsx", "cells": "Sheet!A1:B2"},
                }
            }
        ],
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    run(
        SimpleNamespace(
            command="edit",
            workspace=str(tmp_path),
            source="a.xlsx",
            spec="spec.json",
            output="b.xlsx",
        )
    )
    sheet = load_workbook(io.BytesIO((tmp_path / "b.xlsx").read_bytes()))["Τιμές"]
    assert [[cell.value for cell in row] for row in sheet] == [["Κωδικός", "Τιμή"], ["K-1", 4.5]]


def test_the_model_learns_where_its_charts_went(tmp_path):
    _, result = _edit(
        _workbook(tmp_path / "a.xlsx", kept_in_place=False),
        {"sheet": "Πωλήσεις", "charts": [CHART]},
    )
    brief = written_result({"status": "edited", "content": result, "details": {}, "next": ""})
    (sheet,) = brief["sheets"]
    assert sheet["charts"] == [{"chart": "bar", "title": "Ανά πόλη", "anchor": "D1"}]


@pytest.mark.parametrize("kept_in_place", [False, True])
@pytest.mark.parametrize("what", ["cell", "column_widths"])
def test_a_change_of_a_missing_sheet_says_how_to_add_one(tmp_path, kept_in_place, what):
    source = _workbook(tmp_path / "book.xlsx", kept_in_place=kept_in_place)
    change = {"sheet": "Σύνοψη", "cell": "A1", "value": "Πόλη"}
    if what == "column_widths":
        change = {"sheet": "Σύνοψη", "column_widths": {"A": 24}}
    with pytest.raises(ValueError, match="add_sheet") as refused:
        _edit(source, change)
    assert "'Σύνοψη'" in str(refused.value) and "'Πωλήσεις'" in str(refused.value)
    # What the message proposes works, in the same call and with the refused change.
    target, _ = _edit(source, {"add_sheet": {"name": "Σύνοψη", "rows": [["Πόλη"]]}}, change)
    assert load_workbook(target).sheetnames == ["Πωλήσεις", "Σύνοψη"]


def test_the_edit_example_is_a_working_edit(tmp_path):
    from alysis_code.office.cell_reading import every_place
    from alysis_code.office.operations import _workbook_edit_recipe

    book = Workbook()
    book.active.title = "Sheet1"
    for row in range(1, 62):
        book.active.append(["Paper", 1, row, 2])
    book.active["A62"] = "Old name"
    source = tmp_path / "book.xlsx"
    book.save(source)
    changes, _ = every_place(source.read_bytes(), _workbook_edit_recipe("")["spec"]["changes"])
    target, _ = _edit(source, *changes)
    assert load_workbook(target)["Sheet1"]["A62"].value.startswith("New name")
    summary = load_workbook(target)["Summary"]
    for row in (2, 3):
        total = summary[f"B{row}"]
        assert (total.data_type, total.value) == ("f", f"=SUMIF(Sheet1!A:A,A{row},Sheet1!E:E)")


@pytest.mark.parametrize("kind", ["new workbook", "added", "added in place"])
def test_one_formula_fills_a_range_of_a_new_sheet(tmp_path, kind):
    new = {
        "name": "Σύνολα",
        "rows": [["Πόλη", "Ευρώ", "Με φόρο", "北京"], ["Αθήνα"], ["Πάτρα", None, ""], ["北京"]],
        "cells": {
            "B2:C4": {
                "formula": "=SUMIF('Πωλήσεις'!$A:$A,$A2,'Πωλήσεις'!$B:$B)*COLUMN(B$1)",
                "format": {"number_format": "0.00"},
            },
            "D2:D4": {"value": "—"},
            "A6": {"formula": "=SUM(B2:B4)"},
        },
    }
    if kind == "new workbook":
        data = {"name": "Πωλήσεις", "rows": [["Πόλη", "Ευρώ"], *map(list, CITIES)]}
        target = tmp_path / "new.xlsx"
        sheets.create({"sheets": [data, new]}, target, tmp_path)
    else:
        source = _workbook(tmp_path / "book.xlsx", kept_in_place=kind == "added in place")
        target, _ = _edit(source, {"add_sheet": new})
    sheet = load_workbook(target)["Σύνολα"]
    for row in (2, 3, 4):
        for letter in "BC":
            cell = sheet[f"{letter}{row}"]
            assert cell.value == (
                f"=SUMIF('Πωλήσεις'!$A:$A,$A{row},'Πωλήσεις'!$B:$B)*COLUMN({letter}$1)"
            )
            assert (cell.data_type, cell.number_format) == ("f", "0.00")
        assert sheet[f"D{row}"].value == "—"
    assert sheet["A6"].value == "=SUM(B2:B4)"
    assert [sheet[f"A{row}"].value for row in (2, 3, 4)] == ["Αθήνα", "Πάτρα", "北京"]


@pytest.mark.parametrize(
    ("cells", "says"),
    [
        ({"A1:B2": {"value": 1}}, "given twice with different contents: A1 .*, B1 "),
        ({"C2:C4": 1, "C4:C5": 2}, "given twice with different contents: C4 "),
        ({"C4:C2": 1}, "top left"),
        ({"A3:IV5000": 1}, "more than"),
    ],
)
def test_a_range_that_hides_something_or_is_too_large_is_refused(tmp_path, cells, says):
    spec = {"sheets": [{"name": "Data", "rows": [["Stadt", "Betrag"]], "cells": cells}]}
    with pytest.raises(ValueError, match=says):
        sheets.create(spec, tmp_path / "new.xlsx", tmp_path)


def test_a_formula_written_as_text_is_pointed_out(tmp_path):
    def operate(action, name, spec, **arguments):
        (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        done = run_operation(
            tmp_path,
            {"action": action, "spec": "spec.json", "output": name, **arguments},
            read_guard=lambda _path: None,
            write_guard=lambda _path: None,
        )
        return done.get("check_before_answering")

    rows = [["Είδος", "Ποσό"], ["Χαρτί", 3], ["Σύνολο", "=SUM(B2:B2)"]]
    [said] = operate(
        "create", "a.xlsx", {"sheets": [{"name": "Έξοδα", "rows": rows}]}, format="xlsx"
    )
    assert said.startswith("1 of the texts") and "Έξοδα!B3 =SUM(B2:B2)" in said
    assert load_workbook(tmp_path / "a.xlsx")["Έξοδα"]["B3"].data_type == "s"

    def edit(name, *changes):
        digest = hashlib.sha256((tmp_path / "a.xlsx").read_bytes()).hexdigest()
        spec = {"expected_source_sha256": digest, "changes": list(changes)}
        return operate("edit", name, spec, source="a.xlsx")

    # Such a text isn't checked as a formula besides.
    [said] = edit(
        "b.xlsx",
        {"add_sheet": {"name": "Résumé", "rows": [["Total", {"value": "=SUM(Έξοδα!B:B)"}]]}},
        {"sheet": "Έξοδα", "cell": "B3", "value": "=A2*2"},
    )
    assert said.startswith("2 of the texts") and "Résumé!B1" in said and "Έξοδα!B3" in said
    # Formulas, and texts that only begin with the sign.
    assert not edit(
        "c.xlsx",
        {"add_sheet": {"name": "Résumé", "rows": [["=> voir", {"formula": "=SUM(Έξοδα!B:B)"}]]}},
        {"sheet": "Έξοδα", "cell": "A5", "value": "=== Ende ==="},
        {"sheet": "Έξοδα", "cell": "B3", "formula": "=SUM(B2:B2)"},
    )


def test_a_new_sheet_with_a_chart_keeps_the_page_it_was_given(tmp_path):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=True)
    path, _ = _edit(
        source,
        {"add_sheet": {"name": "Διάγραμμα", "page_setup": {"orientation": "portrait"}}},
        {
            "sheet": "Διάγραμμα",
            "charts": [
                {
                    **CHART,
                    "categories": "Πωλήσεις!A2:A4",
                    "series": [{"name": "Ευρώ", "values": "Πωλήσεις!B2:B4"}],
                }
            ],
        },
    )
    new = load_workbook(path)["Διάγραμμα"]
    assert new.page_setup.orientation == "portrait" and int(new.page_setup.paperSize) == 9


# Sizes 1 to 7 are US ones, and a page that names none is US Letter; 9 is A4, 8 is A3.
@pytest.mark.parametrize("kept_in_place", [True, False])
@pytest.mark.parametrize("paper, added", [(None, 1), (5, 1), (9, 9), (8, 9)])
def test_what_is_added_prints_on_letter_where_the_workbook_does(
    tmp_path, paper, added, kept_in_place
):
    source = _workbook(tmp_path / "a.xlsx", kept_in_place=kept_in_place)
    book = load_workbook(source)
    book["Πωλήσεις"].page_setup.orientation = "landscape"
    book["Πωλήσεις"].page_setup.paperSize = paper
    book.create_sheet("Σημειώσεις")
    book.save(source)
    path, _ = _edit(
        source,
        {"add_sheet": {"name": "Résumé", "rows": [["Ville"]]}},
        {"sheet": "Σημειώσεις", "page_setup": {"orientation": "landscape"}},
    )
    path, _ = _edit(
        path,
        {"add_sheet": {"name": "Aushang", "rows": [["Stadt"]], "page_setup": {"paper": "A4"}}},
        output="more.xlsx",
    )
    book = load_workbook(path)
    printed = [int(book[name].page_setup.paperSize) for name in ("Résumé", "Σημειώσεις", "Aushang")]
    assert printed == [added, added, 9]
    assert book["Πωλήσεις"].page_setup.paperSize == paper
