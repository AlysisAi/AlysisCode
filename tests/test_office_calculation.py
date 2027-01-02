from __future__ import annotations

import hashlib
import json
import os
import threading
import zipfile
from contextlib import closing
from datetime import datetime, time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import openpyxl
import pytest
import xlsxwriter
from lxml import etree

from alysis_code.artifact_checks import ArtifactChecks, show_first_pages
from alysis_code.office import sheets
from alysis_code.office.__main__ import run
from alysis_code.office.calculation import NS
from alysis_code.office.operations import run_operation


def calculate(root, source="source.xlsx", output="calculated.xlsx"):
    return run(
        SimpleNamespace(workspace=str(root), command="recalculate", source=source, output=output)
    )


def _operation(root, monkeypatch, action, spec, output, **more):
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(root / "missing"))
    (root / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    return run_operation(
        root,
        {"action": action, "format": "xlsx", "spec": "spec.json", "output": output, **more},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )


def _change(root, monkeypatch, source, changes, output="b.xlsx"):
    digest = hashlib.sha256((root / source).read_bytes()).hexdigest()
    spec = {"expected_source_sha256": digest, "changes": changes}
    return _operation(root, monkeypatch, "edit", spec, output, source=source)


def _saved_results(path, sheet, *cells):
    with zipfile.ZipFile(path) as archive:  # Excel still calculates it anew.
        assert sheets.wants_calculation(etree.fromstring(archive.read("xl/workbook.xml")))
    with closing(openpyxl.load_workbook(path, data_only=True)) as book:
        return [book[sheet][cell].value for cell in cells]


def test_without_a_calculator_new_and_changed_workbooks_keep_the_results_that_are_sure(
    tmp_path, monkeypatch
):
    rows = [
        ["Είδος", "Ποσό", "ΦΠΑ"],
        ["Ενοίκιο", 500, {"formula": "=ROUND(B2*0.24,2)"}],
        ["Ρεύμα", 80.5, {"formula": "=ROUND(B3*0.24,2)"}],
        ["Σύνολο", {"formula": "=SUM(B2:B3)"}, {"formula": "=SUM(C2:C3)"}],
        [{"formula": '=IF(B4>500,"πάνω","")'}, {"formula": "=B4+C4"}],
    ]
    spec = {"sheets": [{"name": "Κόστος", "rows": rows}]}
    made = _operation(tmp_path, monkeypatch, "create", spec, "a.xlsx")
    assert made["calculation"]["state"] == "passed" and "tell_the_person" not in made
    assert made["calculation"]["results"][-1]["value"] == "719.82"
    cells = ("B4", "C2", "C4", "A5", "B5")
    assert _saved_results(tmp_path / "a.xlsx", "Κόστος", *cells) == [
        *(580.5, 120, pytest.approx(139.32), "πάνω", pytest.approx(719.82)),
    ]

    changes = [
        {"sheet": "Κόστος", "cell": "B2", "value": 100},
        {"sheet": "Κόστος", "cell": "D2", "formula": "=TODAY()"},
        {"sheet": "Κόστος", "cell": "D3", "formula": "=D2+B2"},
        {"sheet": "Κόστος", "cell": "D4", "formula": "=B2-100"},
    ]
    changed = _change(tmp_path, monkeypatch, "a.xlsx", changes)
    assert changed["calculation"]["state"] == "unavailable"
    said = changed["tell_the_person"]
    assert "2 of the 9 formulas" in said and "Κόστος!D2, Κόστος!D3." in said
    assert _saved_results(tmp_path / "b.xlsx", "Κόστος", *cells, "D2", "D3", "D4") == [
        *(180.5, 24, pytest.approx(43.32), None, pytest.approx(223.82), None, None, 0),
    ]


def test_without_a_calculator_a_division_by_zero_is_reported(tmp_path, monkeypatch):
    rows = [["Anteil", 0], ["Summe", {"formula": "=10/B1"}]]
    made = _operation(
        tmp_path, monkeypatch, "create", {"sheets": [{"name": "Übersicht", "rows": rows}]}, "a.xlsx"
    )
    assert made["calculation"]["state"] == "failed"
    [error] = made["calculation"]["errors"]
    assert (error["cell"], error["value"]) == ("B2", "#DIV/0!")
    assert _saved_results(tmp_path / "a.xlsx", "Übersicht", "B2") == ["#DIV/0!"]


def test_a_change_of_look_alone_keeps_the_saved_results(tmp_path, monkeypatch):
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        sheet = book.add_worksheet("Κόστος")
        sheet.write_row("A1", [1, 2])
        sheet.write_formula("C1", "=SUM(A1:B1)", None, 41)  # As the person's own program saved it.
        sheet.autofilter("A1:C1")
    calculated_by_its_program(tmp_path / "a.xlsx")
    look = [{"sheet": "Κόστος", "cell": "A1", "format": {"bold": True}}]
    changed = _change(tmp_path, monkeypatch, "a.xlsx", look)
    assert changed["calculation"]["state"] == "unchanged"
    with closing(openpyxl.load_workbook(tmp_path / "b.xlsx", data_only=True)) as book:
        assert book.active["C1"].value == 41


@pytest.fixture
def price_list(tmp_path):
    """A person's workbook, with functions that nothing here can calculate."""
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        prices, order = book.add_worksheet("Τιμές"), book.add_worksheet("Παραγγελία")
        prices.write_column("A1", ["ελιές", "μέλι", "τυρί"])
        prices.write_column("B1", [4, 9, 12.5])
        order.write_column("A1", ["μέλι", "τυρί"])
        for row, price in enumerate([9, 12.5], 1):
            order.write_formula(f"B{row}", f"=VLOOKUP(A{row},Τιμές!A$1:B$3,2,FALSE)", None, price)
        order.write_formula("B3", "=SUM(B1:B2)", None, 21.5)
        order.write_formula("C1", '=TEXT(B3,"0.00")', None, "21.50")
        order.write_formula("C2", '=IF(B3>LARGE(Τιμές!B:B,1),TODAY(),"")', None, 46000)
        order.write_formula("C3", "=LARGE(Τιμές!B:B,1)+LEN(A9)", None, 12.5)
        order.write_array_formula("D1:D2", "{=LARGE(Τιμές!B1:B3,1)*{1;2}}", None, 12.5)
        order.write_number("D2", 25)
        order.write_formula("E1", "=LEN(D2)", None, 2)
        book.define_name("Σύνολο", "=Παραγγελία!$B$3")
        order.write_formula("E2", "=LEN(Σύνολο)", None, 4)
    calculated_by_its_program(tmp_path / "a.xlsx")
    return ("B1", "B2", "B3", "C1", "C2", "C3", "D1", "E1", "E2")


@pytest.mark.parametrize(
    ("change", "results"),
    [
        # A cell nothing uses: only today's date and what goes by a name are open.
        (("Παραγγελία", "G1", "σημείωση"), (9, 12.5, 21.5, "21.50", None, 12.5, 12.5, 2, None)),
        (("Παραγγελία", "A9", "μέλι"), (9, 12.5, 21.5, "21.50", None, None, 12.5, 2, None)),
        (("Παραγγελία", "A2", "ελιές"), (9, None, None, None, None, 12.5, 12.5, 2, None)),
        (("Τιμές", "B3", 13), (None,) * 9),
        (("Τιμές", "B4", 13), (9, 12.5, 21.5, "21.50", None, None, 12.5, 2, None)),
        # A result typed over: what counts it is worked out from it and from one that was kept.
        (("Παραγγελία", "B1", 1), (1, 12.5, 13.5, None, None, 12.5, 12.5, 2, None)),
    ],
)
def test_an_edit_keeps_the_results_that_rest_on_no_changed_cell(
    tmp_path, monkeypatch, price_list, change, results
):
    sheet, cell, value = change
    edit = [{"sheet": sheet, "cell": cell, "value": value}]
    changed = _change(tmp_path, monkeypatch, "a.xlsx", edit)
    assert _saved_results(tmp_path / "b.xlsx", "Παραγγελία", *price_list) == list(results)
    empty = [cell for cell, result in zip(price_list, results, strict=True) if result is None]
    assert f"{len(empty)} of the " in changed["tell_the_person"]


@pytest.mark.parametrize(
    "formula",
    [
        # Excel sums as many cells as the first range has, and B1:B2 is not all of them.
        '=SUMIF(A1:A5,">1",B1)',
        "=AVERAGEIF(A1:A5,A2,B1:B2)",
        # The range between two cells, of which a function or a bracket gives one.
        "=SUM(B2:INDEX(C2:C5,3))",
        "=SUM(INDEX(A1:A5,1):INDEX(C1:C5,5))",
        "=SUM(B1:_xlfn.XLOOKUP(1,A1:A5,C1:C5))",
        "=SUM((B1):(B5))",
        "=SUM(B1 : (B5))",
        # A macro can read what it likes.
        "=ΔΙΚΗ_ΜΟΥ(A1)",
    ],
)
def test_a_formula_that_uses_cells_it_does_not_name_keeps_no_old_result(
    tmp_path, monkeypatch, formula
):
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        sheet = book.add_worksheet("Κόστος")
        for row in range(5):
            sheet.write_row(row, 0, [row + 1, 10, 20])
        sheet.write_formula("E1", formula, None, 41)
        sheet.write_formula("E2", '=SUMIF(A1:A2,">1",C1)', None, 42)
    calculated_by_its_program(tmp_path / "a.xlsx")
    change = [{"sheet": "Κόστος", "cell": "B4", "value": 1000}]
    _change(tmp_path, monkeypatch, "a.xlsx", change)
    assert _saved_results(tmp_path / "b.xlsx", "Κόστος", "E1", "E2") == [None, 42]


@pytest.mark.parametrize(
    ("name", "formula"),
    [
        *(("Qty", "=SUM(Qty)"), ("VAT", "=A2*VAT"), ("fx", "=A2*Κόστος!fx"), ("A", "=A+1")),
        # Past the last column or row of a sheet, or in no row at all: no cells either.
        *(("XYZ1", "=A2*XYZ1"), ("FX2000000", "=SUM(FX2000000)"), ("TAX0", "=A2*TAX0")),
    ],
)
def test_a_name_that_reads_like_a_column_is_no_cells(tmp_path, monkeypatch, name, formula):
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        sheet = book.add_worksheet("Κόστος")
        sheet.write_column("A2", [10, 20, 30])
        sheet.write_formula("C1", formula, None, 41)
        sheet.write_formula("C2", "=SUM($A:$A)+SUM(4:4)+$A$2+SUM(A2:A3)", None, 42)
    # As another program names cells; the writer here refuses some of these.
    with zipfile.ZipFile(tmp_path / "a.xlsx") as package:
        parts = {part: package.read(part) for part in package.namelist()}
    names = f'<definedNames><definedName name="{name}">Κόστος!$A$2</definedName></definedNames>'
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        b"</sheets>", b"</sheets>" + names.encode()
    )
    with zipfile.ZipFile(tmp_path / "a.xlsx", "w") as package:
        for part, data in parts.items():
            package.writestr(part, data)
    calculated_by_its_program(tmp_path / "a.xlsx")
    change = [{"sheet": "Κόστος", "cell": "A2", "value": 1}]
    changed = _change(tmp_path, monkeypatch, "a.xlsx", change)
    assert changed["calculation"]["state"] == "unavailable"
    assert _saved_results(tmp_path / "b.xlsx", "Κόστος", "C1", "C2") == [None, 103]


def test_saved_results_nobody_can_vouch_for_are_not_kept(tmp_path, monkeypatch, price_list):
    with zipfile.ZipFile(tmp_path / "a.xlsx") as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        b"<calcPr ", b'<calcPr calcMode="manual" '
    )
    assert b"manual" in parts["xl/workbook.xml"]
    with zipfile.ZipFile(tmp_path / "a.xlsx", "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    edit = [{"sheet": "Παραγγελία", "cell": "G1", "value": 1}]
    _change(tmp_path, monkeypatch, "a.xlsx", edit)
    assert _saved_results(tmp_path / "b.xlsx", "Παραγγελία", "B1", "C1") == [None, None]


def _work_out(tmp_path, fill, options=None):
    from alysis_code.office.calculation import work_out

    with xlsxwriter.Workbook(tmp_path / "source.xlsx", options or {}) as book:
        fill(book)
    result = work_out(tmp_path / "source.xlsx", tmp_path / "out.xlsx")
    missing = {place.rpartition("!")[2] for place in result["missing"]}
    return missing, {item["cell"]: item["value"] for item in result["results"]}


def test_old_results_of_an_array_formula_are_not_counted_as_typed_values(tmp_path):
    def fill(book):
        sheet = book.add_worksheet("数据")
        sheet.write_column("A1", [3, 1, 2])
        sheet.write_dynamic_array_formula("B1:B3", "=SORT(A1:A3)", None, 9)
        sheet.write_column("B2", [9, 9])
        sheet.write_formula("C5", "=SUM(B2:B3)")
        sheet.write_formula("C6", "=SUM(B4:B9)")  # It may fill more cells than it did.
        sheet.write_formula("C7", "=SUM(A1:A3)")
        sheet.write_formula("C8", "=SUM(A:A)")
        sheet.write_formula("C9", "=SUM(B:B)")

    missing, results = _work_out(tmp_path, fill)
    assert missing == {"B1", "C5", "C6", "C9"} and results == {"C7": "6", "C8": "6"}


def test_dates_other_sheets_errors_and_whole_columns(tmp_path):
    def fill(book):
        day = book.add_format({"num_format": "d. mmm yyyy"})
        sheet, other = book.add_worksheet("Übersicht"), book.add_worksheet("Tom's Liste")
        other.write_column("A1", ["Miete", "Strom", "Miete"])
        other.write_column("B1", [500, 80.5, 20])
        other.write_datetime("C1", datetime(2026, 12, 25), day)
        other.write_datetime("C2", datetime(2026, 12, 25, 18, 30), day)
        other.write_formula("D1", "=NA()", None, "#N/A")
        sheet.write_formula("A1", "=SUMIF('Tom''s Liste'!A:A,\"miete\",'Tom''s Liste'!B:B)")
        sheet.write_formula("A2", "='Tom''s Liste'!C1+7", day)
        sheet.write_formula("A3", "='Tom''s Liste'!C2+7", day)
        sheet.write_formula("A4", "='Tom''s Liste'!D1+7")
        sheet.write_formula("A5", "=[1]Miete!A1+7")
        sheet.write_formula("A6", "=COUNTIF('Tom''s Liste'!A:A,\"<>Miete\")")
        sheet.write_formula("A7", "=MAX('Tom''s Liste'!2:3)")

    missing, results = _work_out(tmp_path, fill)
    assert missing == {"D1", "A4", "A5", "A6"}
    late = {"A3": "46388.7708333333", "A7": "46381.7708333333"}
    assert results == {"A1": "520", "A2": "46388", **late}


# Row 1: a day, half past nine, five o'clock, half past six in the evening of that day; row 2:
# two lengths of time, a day in 1900 and half past nine as counted up by a program.
_TIMES = {
    "=B1": 0.395833333333333,
    "=D1": 46381.7708333333,
    "=A2": 0.3125,
    "=C2": 5,
    "=C1-B1": 0.3125,
    "=(C1-B1)*24": 7.5,
    "=A1+B1": 46381.3958333333,
    "=A1-B1": 46380.6041666667,
    "=B1+1": 1.39583333333333,
    "=D1-7": 46374.7708333333,
    "=D1-A1": pytest.approx(0.770833333333, abs=1e-10),
    "=C2+1": 6,
    "=A1-C2": 46376,
    "=SUM(A2:B2)": 1.40625,
    "=MAX(B1:C1)": 0.708333333333333,
    "=INT(D1)": 46381,
    "=C1>B1": 1,
    "=D1>A1": 1,
    "=A1=INT(D1)": 1,
    "=B1=D2": 1,
    "=D1<=A1": 0,
    '=COUNTIF(B1:C1,">0.5")': 1,
    '=IF(C1>B1,"αργά",B1)': "αργά",
}


def _times(book):
    sheet = book.add_worksheet("Βάρδιες")
    day, clock, length = (
        book.add_format({"num_format": shown}) for shown in ("d mmm yyyy", "hh:mm", "[h]:mm")
    )
    sheet.write_datetime("A1", datetime(2026, 12, 25), day)
    sheet.write_datetime("B1", time(9, 30), clock)
    sheet.write_datetime("C1", time(17), clock)
    sheet.write_datetime("D1", datetime(2026, 12, 25, 18, 30), day)
    sheet.write_number("A2", 7.5 / 24, length)
    sheet.write_number("B2", 26.25 / 24, length)
    sheet.write_number("C2", 5, day)
    sheet.write_number("D2", 0.39583333333333298, clock)
    for row, formula in enumerate(_TIMES, 4):
        sheet.write_formula(row, 0, formula)


def _shown(results):
    return [text if text == "αργά" else float(text) for text in results]


def test_dates_and_times_count_as_the_numbers_a_workbook_keeps(tmp_path):
    missing, results = _work_out(tmp_path, _times)
    assert not missing and _shown(results.values()) == list(_TIMES.values())


def test_a_spreadsheet_program_counts_dates_and_times_the_same_way(tmp_path, real_calculator):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        _times(book)
    results = calculate(tmp_path)["calculation"]["results"]
    assert _shown(item["value"] for item in results) == list(_TIMES.values())


def test_only_what_a_cell_can_hold_is_saved_as_a_result():
    from alysis_code.office.calculation import save_result

    for value in (time(9, 30), datetime(2026, 12, 25, 9, 30), timedelta(hours=7), [1]):
        cell = etree.fromstring(f'<c xmlns="{NS}" r="A1"><f>B1</f></c>')
        assert not save_result(cell, value) and cell.find(f"{{{NS}}}v") is None


def test_a_file_with_a_time_saved_as_no_number_can_be_changed(tmp_path, monkeypatch):
    with xlsxwriter.Workbook(tmp_path / "a.xlsx") as book:
        sheet = book.add_worksheet("Βάρδιες")
        sheet.write_datetime("A1", time(9, 30), book.add_format({"num_format": "hh:mm"}))
        sheet.write_formula("B1", "=IF(LEN(C1)=0,A1,0)", None, "datetime.time(9, 30)")
    calculated_by_its_program(tmp_path / "a.xlsx")
    with zipfile.ZipFile(tmp_path / "a.xlsx") as package:
        parts = {name: package.read(name) for name in package.namelist()}
    sheet = "xl/worksheets/sheet1.xml"
    parts[sheet] = parts[sheet].replace(b' t="str"', b"")
    assert b"<v>datetime.time(9, 30)</v>" in parts[sheet]
    with zipfile.ZipFile(tmp_path / "a.xlsx", "w") as package:
        for name, data in parts.items():
            package.writestr(name, data)
    _change(tmp_path, monkeypatch, "a.xlsx", [{"sheet": "Βάρδιες", "cell": "D1", "value": 1}])
    assert _saved_results(tmp_path / "b.xlsx", "Βάρδιες", "B1") == [None]


@pytest.mark.parametrize("options", [{"date_1904": True}, {}])
def test_a_workbook_that_counts_in_its_own_way_gets_no_results(tmp_path, options):
    def fill(book):
        book.add_worksheet().write_formula("A1", "=DATE(2026,12,25)")

    missing, results = _work_out(tmp_path, fill, options)
    assert (missing, results) == (({"A1"}, {}) if options else (set(), {"A1": "46381"}))


def test_unavailable_calculator_preserves_original(tmp_path, monkeypatch):
    monkeypatch.setattr("alysis_code.office.calculation.renderer_path", lambda: None)
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        book.add_worksheet().write_formula("A1", "=2+2", None, 999)
    original = (tmp_path / "source.xlsx").read_bytes()
    with pytest.raises(ValueError, match="unavailable"):
        calculate(tmp_path)
    assert (tmp_path / "source.xlsx").read_bytes() == original
    assert not (tmp_path / "calculated.xlsx").exists()


def test_authoring_preserves_functions_and_reports_an_unavailable_calculator(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))
    formula = "=LARGE(A1:A3,2)"
    spec = {"sheets": [{"name": "Data", "rows": [[1], [4], [7], [{"formula": formula}]]}]}
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    result = run(
        SimpleNamespace(
            workspace=str(tmp_path),
            command="create",
            format="xlsx",
            spec="spec.json",
            output="source.xlsx",
        )
    )
    assert result["content"]["formula_count"] == 1
    assert result["content"]["formula_results"] == "not_calculated"
    assert result["calculation"]["state"] == "unavailable"
    assert "1 of the 1 formulas" in result["tell_the_person"] and "Data!A4" in str(result)
    with closing(openpyxl.load_workbook(tmp_path / "source.xlsx")) as book:
        assert book.active["A4"].value == formula
    with closing(openpyxl.load_workbook(tmp_path / "source.xlsx", data_only=True)) as book:
        assert book.active["A4"].value is None


@pytest.fixture
def real_calculator(monkeypatch):
    executable = os.environ.get("ALYSIS_TEST_OFFICE_SOFFICE")
    if not executable:
        pytest.skip("Set ALYSIS_TEST_OFFICE_SOFFICE to exercise an installed real calculator")
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", executable)


def test_functions_newer_than_excel_2007_calculate_instead_of_naming_errors(
    tmp_path, real_calculator
):
    formulas = ['=IFS(A1>2,"πάνω",TRUE,"κάτω")', "=STDEV.S(A1:A3)", '=TEXTJOIN(",",TRUE,A1:A3)']
    rows = [[1], [2], [3], *([{"formula": formula}] for formula in formulas)]
    (tmp_path / "spec.json").write_text(
        json.dumps({"sheets": [{"name": "Data", "rows": rows}]}), encoding="utf-8"
    )
    result = run(
        SimpleNamespace(
            workspace=str(tmp_path),
            command="create",
            format="xlsx",
            spec="spec.json",
            output="source.xlsx",
        )
    )
    assert result["calculation"]["state"] == "passed"
    assert [item["value"] for item in result["calculation"]["results"]] == ["κάτω", "1", "1,2,3"]


@pytest.mark.parametrize("name", ["2026", "Q1", "R2", "2026年", "Έσοδα", "It's"])
def test_formulas_reach_sheets_whose_names_need_quotes(tmp_path, real_calculator, name):
    quoted = "'" + name.replace("'", "''") + "'"
    reference = quoted if "'" in name else name
    sheets = [
        {"name": name, "rows": [[7]]},
        {"name": "Total", "rows": [[{"formula": f"={reference}!A1*2"}]]},
    ]
    (tmp_path / "spec.json").write_text(json.dumps({"sheets": sheets}), encoding="utf-8")
    result = run(
        SimpleNamespace(
            workspace=str(tmp_path),
            command="create",
            format="xlsx",
            spec="spec.json",
            output="source.xlsx",
        )
    )
    assert result["calculation"]["results"][0]["value"] == "14"
    with closing(openpyxl.load_workbook(tmp_path / "source.xlsx")) as book:
        stored = book["Total"]["A1"].value
    assert stored == f"={reference if name == 'Έσοδα' else quoted}!A1*2"


def test_whole_column_and_row_references_can_be_created_edited_and_recalculated(
    tmp_path, real_calculator
):
    formulas = [
        "=SUM('Έξοδα'!B:B)",
        "=SUM('Έξοδα'!$2:$2)",
        "=VLOOKUP(\"β\",'Έξοδα'!$A:$B,2,FALSE)",
    ]
    sheets = [
        {"name": "Έξοδα", "rows": [["α", 3], ["β", 4]]},
        {"name": "Total", "rows": [[{"formula": formula}] for formula in formulas]},
    ]
    (tmp_path / "spec.json").write_text(json.dumps({"sheets": sheets}), encoding="utf-8")

    def operation(command, **paths):
        result = run(
            SimpleNamespace(workspace=str(tmp_path), command=command, format="xlsx", **paths)
        )
        return result, [item["value"] for item in result["calculation"]["results"]]

    created, values = operation("create", spec="spec.json", output="source.xlsx")
    assert values == ["7", "4", "4"]
    change = {"sheet": "Έξοδα", "cell": "B2", "value": 10}
    (tmp_path / "edit.json").write_text(
        json.dumps({"expected_source_sha256": created["sha256"], "changes": [change]})
    )
    _, values = operation("edit", source="source.xlsx", spec="edit.json", output="edited.xlsx")
    assert values == ["13", "10", "10"]
    _, values = operation("recalculate", source="edited.xlsx", output="again.xlsx")
    assert values == ["13", "10", "10"]


def test_create_and_edit_publish_recalculated_bytes_for_readers(tmp_path, real_calculator):
    from alysis_code.office.operations import run_operation

    spec_path = tmp_path / "spec.json"
    formula = "=SUM('Mesures'!B2:B3)"
    spec = {
        "sheets": [
            {
                "name": "Synthèse",
                "rows": [["Durée totale des interventions", {"formula": formula}]],
                "header_row": True,
                "column_widths": [16, 14],
            },
            {"name": "Mesures", "rows": [["Lieu", "Minutes"], ["Liège", 22], ["Genève", 13]]},
        ]
    }
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    guards = {"read_guard": lambda _: None, "write_guard": lambda _: None}
    created = run_operation(
        tmp_path,
        {
            "action": "create",
            "format": "xlsx",
            "spec": "spec.json",
            "output": "first.xlsx",
        },
        **guards,
    )
    spec_path.write_text(
        json.dumps(
            {
                "expected_source_sha256": created["sha256"],
                "changes": [{"sheet": "Mesures", "cell": "B3", "value": 18}],
            }
        ),
        encoding="utf-8",
    )
    edited = run_operation(
        tmp_path,
        {
            "action": "edit",
            "source": "first.xlsx",
            "spec": "spec.json",
            "output": "second.xlsx",
        },
        **guards,
    )
    for receipt, name, wanted in [(created, "first.xlsx", 35), (edited, "second.xlsx", 40)]:
        output = tmp_path / name
        assert receipt["calculation"]["state"] == "passed"
        assert receipt["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
        with closing(openpyxl.load_workbook(output)) as book:
            assert book.active["B1"].value == formula
            assert book.active["A1"].alignment.wrap_text
        with closing(openpyxl.load_workbook(output, data_only=True)) as book:
            assert book.active["B1"].value == wanted
    evidence = edited["details"]["revision_evidence"]
    assert (
        evidence["source_sha256"] == created["sha256"]
        and evidence["output_sha256"] == edited["sha256"]
    )
    assert evidence["cell_edits"]["examples"] == [
        {
            "sheet": "Mesures",
            "cell": "B3",
            "previous": {"type": "n", "value": 13},
            "current": {"type": "n", "value": 18},
        }
    ]
    assert evidence["formula_displays"]["examples"] == [
        {
            "sheet": "Synthèse",
            "cell": "B1",
            "previous": {"type": "n", "value": 35},
            "current": {"type": "n", "value": 40},
            "numeric_difference": "5",
        }
    ]


@pytest.mark.parametrize("linked", [True, False])
def test_input_check_challenges_authoritative_cell_through_helpers_without_changing_delivery(
    tmp_path, real_calculator, linked
):
    from alysis_code.office.operations import run_operation

    check = {
        "input": {"sheet": "Contrôles", "cell": "B2", "value": "clos"},
        "expect": [{"sheet": "Vue", "cell": "A2", "before": 2, "after": 1}],
    }
    spec = {
        "input_check": check,
        "sheets": [
            {"name": "Vue", "rows": [["Ouverts"], [{"formula": "=SUM('Contrôles'!C2:C3)"}]]},
            {
                "name": "Contrôles",
                "rows": [
                    ["ID", "État", "Ouvert"],
                    ["0018", "ouvert", {"formula": '=IF(B2="ouvert",1,0)'} if linked else 1],
                    ["0047", "ouvert", {"formula": '=IF(B3="ouvert",1,0)'} if linked else 1],
                ],
            },
        ],
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    args = {"action": "create", "format": "xlsx", "spec": "spec.json", "output": "rapport.xlsx"}
    guards = {"read_guard": lambda _: None, "write_guard": lambda _: None}
    if not linked:
        with pytest.raises(ValueError, match="Input check failed"):
            run_operation(tmp_path, args, **guards)
        assert not (tmp_path / "rapport.xlsx").exists()
        return
    result = run_operation(tmp_path, args, **guards)
    test = result["calculation"]["input_check"]
    assert test["state"] == "passed" and test["source_sha256"] == result["sha256"]
    assert (
        test["outputs"][0]["previous"]["value"] == 2 and test["outputs"][0]["current"]["value"] == 1
    )
    with closing(openpyxl.load_workbook(tmp_path / "rapport.xlsx", data_only=True)) as book:
        assert book["Contrôles"]["B2"].value == "ouvert" and book["Vue"]["A2"].value == 2
    assert set(p.name for p in tmp_path.iterdir()) == {"spec.json", "rapport.xlsx"}


def test_shared_decision_example_recalculates_visible_choice_and_tie(tmp_path, real_calculator):
    from alysis_code.bots.owl_documents import guide
    from alysis_code.office.operations import run_operation

    guards = {"read_guard": lambda _: None, "write_guard": lambda _: None}
    described = run_operation(tmp_path, {"action": "describe", "format": "xlsx"}, **guards)
    example = described["guide"]["decision_example"]
    assert guide("xlsx")["spec"]["decision_example"] == example
    rows = [["Reorder first"], [], [], ["Part", "Days of stock"]]
    for row in (2, 3, 4):
        rows.append(
            [
                {"formula": f"=Stock!A{row}"},
                {"formula": f'=IF(Stock!C{row}>0,Stock!B{row}/Stock!C{row},"")'},
            ]
        )
    spec = {
        "sheets": [
            {"name": "Review", "rows": rows, "cells": example["cells"]},
            {
                "name": "Stock",
                "rows": [
                    ["Part", "On hand", "Daily use"],
                    ["Valves", 12, 4],
                    ["Belts", 20, 5],
                    ["Fuses", 36, 4],
                ],
            },
        ],
        "input_check": {
            "input": {"sheet": "Stock", "cell": "B2", "value": 24},
            "expect": [
                {"sheet": "Review", "cell": "A2", "before": "Valves", "after": "Belts"},
                {"sheet": "Review", "cell": "B5", "before": 3, "after": 6},
            ],
        },
    }
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec))
    created = run_operation(
        tmp_path,
        {"action": "create", "format": "xlsx", "spec": "spec.json", "output": "review.xlsx"},
        **guards,
    )
    tie = {
        "input": {"sheet": "Stock", "cell": "B2", "value": 16},
        "expect": [
            {"sheet": "Review", "cell": "A2", "before": "Valves", "after": "Multiple options tied"}
        ],
    }
    spec_path.write_text(json.dumps({"input_check": tie}))
    inspected = run_operation(
        tmp_path, {"action": "inspect", "source": "review.xlsx", "spec": "spec.json"}, **guards
    )
    for check, expected in (
        (created["calculation"]["input_check"], "Belts"),
        (inspected["input_check"], "Multiple options tied"),
    ):
        assert check["state"] == "passed" and check["source_sha256"] == created["sha256"]
        headline = check["outputs"][0]
        assert (headline["sheet"], headline["cell"]) == ("Review", "A2")
        assert (headline["previous"]["value"], headline["current"]["value"]) == ("Valves", expected)
    workbook = tmp_path / "review.xlsx"
    assert hashlib.sha256(workbook.read_bytes()).hexdigest() == created["sha256"]
    with closing(openpyxl.load_workbook(workbook, data_only=True)) as book:
        assert book["Review"]["A2"].value == "Valves" and book["Stock"]["B2"].value == 12


def test_real_calculation_replaces_stale_results_preserves_package_and_source(
    tmp_path, real_calculator
):
    source = tmp_path / "source.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet("Έσοδα")
        for row, value in enumerate((13, 7, 11)):
            sheet.write(row, 0, value)
        sheet.write_formula("A4", "=SUM(A1:A3)", None, 999)
        sheet.write_formula("B1", '=IF(A1>0,"ok","")', None, "stale")
        sheet.write_formula("B2", '=IF(A2>0,"","")', None, "stale")
        sheet.write_formula("B3", "=A4=31", None, False)
        sheet.write_formula("B4", "=MEDIAN(A1:A3)", None, -999)
        book.add_worksheet("Summary").write_formula("A1", "='Έσοδα'!A4*2", None, -999)
    original = source.read_bytes()
    result = calculate(tmp_path)
    assert result["calculation"]["state"] == "passed"
    assert result["calculation"]["formula_count"] == 6
    assert result["content"]["needs_recalculation"] is False
    output = tmp_path / "calculated.xlsx"
    assert result["sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert source.read_bytes() == original
    with closing(openpyxl.load_workbook(output, data_only=True)) as book:
        # openpyxl maps a valid empty-string <v/> cache to None. The operation's
        # typed result still distinguishes it from a missing cache.
        assert [book["Έσοδα"][cell].value for cell in ("A4", "B1", "B2", "B3", "B4")] == [
            31,
            "ok",
            None,
            True,
            11,
        ]
        assert book["Summary"]["A1"].value == 62
    assert next(item for item in result["calculation"]["results"] if item["cell"] == "B2") == {
        "sheet": "Έσοδα",
        "cell": "B2",
        "type": "str",
        "value": "",
    }
    with (
        closing(openpyxl.load_workbook(source)) as before,
        closing(openpyxl.load_workbook(output)) as after,
    ):
        assert {
            sheet.title: [(c.coordinate, c.value, c.style_id) for row in sheet for c in row]
            for sheet in before
        } == {
            sheet.title: [(c.coordinate, c.value, c.style_id) for row in sheet for c in row]
            for sheet in after
        }
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(output) as after:
        assert before.namelist() == after.namelist()
        for name in before.namelist():
            if not name.startswith("xl/worksheets/"):
                assert before.read(name) == after.read(name)


def test_real_calculation_reports_errors(tmp_path, real_calculator):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        book.add_worksheet().write_formula("A1", "=1/0", None, 42)
    result = calculate(tmp_path)
    assert result["calculation"]["state"] == "failed"
    assert result["calculation"]["errors"][0]["value"] == "#DIV/0!"
    assert result["content"]["needs_recalculation"] is True


def test_real_calculation_preserves_layout_and_metadata_that_editing_cannot_roundtrip(
    tmp_path, real_calculator
):
    from alysis_code.artifact_checks import ArtifactChecks
    from alysis_code.office import sheets

    source = tmp_path / "source.xlsx"
    with xlsxwriter.Workbook(source) as book:
        book.set_custom_property("Review status", "Draft – Έλεγχος")
        sheet = book.add_worksheet("Δεδομένα")
        sheet.repeat_rows(0)
        sheet.repeat_columns(0)
        sheet.print_area("A1:C3")
        sheet.set_landscape()
        sheet.write_row("A1", ["Input", "Result", "Note"])
        sheet.write("A2", 21)
        sheet.write_formula("B2", "=A2*2", None, 999)
        sheet.conditional_format(
            "B2",
            {
                "type": "cell",
                "criteria": ">",
                "value": 40,
                "format": book.add_format({"bg_color": "#e4f5df"}),
            },
        )
    original = source.read_bytes()
    assert not sheets.inspect(source)["editable"]
    # LibreOffice writes this ordinary-formula recalculation flag on save.
    from alysis_code.office.calculation import NS, _write_parts, _xml

    with zipfile.ZipFile(source) as archive:
        tree = _xml(archive.read("xl/worksheets/sheet1.xml"))
        tree.find(f".//{{{NS}}}f").set("aca", "false")
        from lxml import etree

        _write_parts(
            original, {"xl/worksheets/sheet1.xml": etree.tostring(tree)}, tmp_path / "flagged.xlsx"
        )
    source.write_bytes((tmp_path / "flagged.xlsx").read_bytes())
    original = source.read_bytes()
    result = calculate(tmp_path)
    assert result["calculation"]["state"] == "passed"
    with closing(openpyxl.load_workbook(tmp_path / "calculated.xlsx", data_only=True)) as book:
        assert book.active["B2"].value == 42
    with zipfile.ZipFile(source) as before, zipfile.ZipFile(tmp_path / "calculated.xlsx") as after:
        assert before.namelist() == after.namelist()
        for name in before.namelist():
            if name != "xl/worksheets/sheet1.xml":
                assert before.read(name) == after.read(name)
    assert source.read_bytes() == original
    report = ArtifactChecks(tmp_path).check("calculated.xlsx")
    assert (
        next(item for item in report["items"] if item["id"] == "calculation")["status"] == "passed"
    )


def test_real_calculation_never_fetches_external_formula_content(tmp_path, real_calculator):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"external-content")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
            book.add_worksheet().write_formula(
                "A1", f'=WEBSERVICE("http://127.0.0.1:{server.server_port}/probe")', None, "stale"
            )
        result = calculate(tmp_path)
        assert requests == []
        assert result["calculation"]["state"] == "failed"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    ("kind", "cached", "error"),
    [
        ("s", "0", "unsupported cache type"),
        ("n", None, "empty result"),
    ],
)
def test_calculation_rejects_unusable_converter_caches(tmp_path, monkeypatch, kind, cached, error):
    from alysis_code.office import calculation

    source = tmp_path / "source.xlsx"
    with xlsxwriter.Workbook(source) as book:
        sheet = book.add_worksheet()
        sheet.write_string("A1", "original string table")
        sheet.write_formula("B1", "=A1", None, "stale")
    original = source.read_bytes()
    with zipfile.ZipFile(source) as archive:
        tree = calculation._xml(archive.read("xl/worksheets/sheet1.xml"))
    cell = next(c for c in tree.iter(f"{{{calculation.NS}}}c") if c.get("r") == "B1")
    cell.set("t", kind)
    cell.find(f"{{{calculation.NS}}}v").text = cached

    def convert(_executable, _input, converted, _profile, **_options):
        calculation._write_parts(
            original,
            {"xl/worksheets/sheet1.xml": calculation.ET.tostring(tree)},
            converted / "input.xlsx",
        )

    monkeypatch.setattr(calculation, "renderer_path", lambda: tmp_path / "calculator")
    monkeypatch.setattr(calculation, "_convert", convert)
    with pytest.raises(ValueError, match=error):
        calculate(tmp_path)
    assert source.read_bytes() == original
    assert not (tmp_path / "calculated.xlsx").exists()


@pytest.mark.parametrize(
    ("formulas", "state"),
    [
        ([("=NOW()", 46000.25), ("=A1+1", 46001.25), ('="Ώρα "&TEXT(A1,"s.000")', "Ώρα 9")], True),
        ([("=RAND()", 0.5)], True),
        ([("=0.1+0.2", 0.30000000000000004), ("=1/3", 0.33333333333333331)], True),
        ([("=NOW()", 46000.25), ("=1+1", 3)], False),
        ([("=0.1+0.2", 0.3001)], False),
        ([("=NOW()", "")], False),
    ],
)
def test_results_that_change_by_themselves_are_not_reported_as_stale(
    tmp_path, real_calculator, formulas, state
):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        sheet = book.add_worksheet()
        for row, (formula, saved) in enumerate(formulas):
            sheet.write_formula(row, 0, formula, None, saved)
    report = ArtifactChecks(tmp_path).check("source.xlsx")
    item = next(item for item in report["items"] if item["id"] == "calculation")
    assert item["status"] == ("passed" if state else "failed")
    assert report["calculation"]["cachedResultsMatch"] is state


def test_a_revision_does_not_list_results_that_differ_only_in_their_last_digit(
    tmp_path, real_calculator
):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        sheet = book.add_worksheet("Έσοδα")
        sheet.write_row("A1", [0.1, 1])
        sheet.write_formula("C1", "=A1+0.2", None, 0.30000000000000004)
        sheet.write_formula("D1", "=B1/3", None, 1 / 3)
        sheet.write_formula("E1", "=B1*2", None, 2)
    digest = hashlib.sha256((tmp_path / "source.xlsx").read_bytes()).hexdigest()
    change = {"sheet": "Έσοδα", "cell": "B1", "value": 1.000001}
    (tmp_path / "edit.json").write_text(
        json.dumps({"expected_source_sha256": digest, "changes": [change]})
    )
    result = run(
        SimpleNamespace(
            workspace=str(tmp_path),
            command="edit",
            source="source.xlsx",
            spec="edit.json",
            output="edited.xlsx",
        )
    )
    displays = result["details"]["revision_evidence"]["formula_displays"]
    assert displays["compared"] == 3
    assert [item["cell"] for item in displays["examples"]] == ["D1", "E1"]


@pytest.mark.parametrize(
    ("width", "value", "shown_as", "reported"),
    [
        (4, 1234567.5, '0.00 "€"', True),
        (4, 1234567.5, "#,###.00", True),
        (18, 1234567.5, '0.00 "€"', False),
        (18, "### Μάιος", "#,###", False),
    ],
)
def test_numbers_that_do_not_fit_their_column_are_reported(
    tmp_path, real_calculator, width, value, shown_as, reported
):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        sheet = book.add_worksheet("Έσοδα")
        sheet.set_column(0, 0, width)
        sheet.write(0, 0, value, book.add_format({"num_format": shown_as}))
    report = ArtifactChecks(tmp_path).check("source.xlsx")
    items = {item["id"]: item for item in report["items"]}
    assert items["render"]["status"] == "passed"
    assert ("number_fit" in items) is reported
    if reported:
        assert items["number_fit"]["status"] == "not_checked"
        assert "page 1" in items["number_fit"]["detail"]


def test_a_changed_date_reaches_the_formulas_that_depend_on_it(tmp_path, real_calculator):
    shown = {"number_format": "dd/mm/yyyy"}
    rows = [
        [{"value": "2026-01-05", "format": shown}, {"value": "2026-01-09", "format": shown}],
        [{"formula": "=MAX(A1:B1)", "format": shown}, {"formula": "=B1-A1"}],
    ]
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "sheets": [{"name": "Προθεσμίες", "rows": rows}],
                "input_check": {
                    "input": {"sheet": "Προθεσμίες", "cell": "B1", "value": "2026-01-15"},
                    "expect": [
                        {
                            "sheet": "Προθεσμίες",
                            "cell": "A2",
                            "before": "2026-01-09",
                            "after": "2026-01-15",
                        },
                        {"sheet": "Προθεσμίες", "cell": "B2", "before": 4, "after": 10},
                    ],
                },
            }
        )
    )
    arguments = {"action": "create", "format": "xlsx", "spec": "spec.json", "output": "a.xlsx"}
    created = run_operation(
        tmp_path, arguments, read_guard=lambda path: None, write_guard=lambda path: None
    )
    assert created["calculation"]["input_check"]["state"] == "passed"
    source = tmp_path / "a.xlsx"
    spec.write_text(
        json.dumps(
            {
                "expected_source_sha256": sheets.inspect(source)["source_sha256"],
                "changes": [{"sheet": "Προθεσμίες", "cell": "B1", "value": "2026-02-20"}],
            }
        )
    )
    run_operation(
        tmp_path,
        {"action": "edit", "source": "a.xlsx", "spec": "spec.json", "output": "b.xlsx"},
        read_guard=lambda path: None,
        write_guard=lambda path: None,
    )
    result = openpyxl.load_workbook(tmp_path / "b.xlsx", data_only=True).active
    assert (result["A2"].value, result["B2"].value) == (datetime(2026, 2, 20), 46)


def _workbook_with_names(path, names: dict[str, str], formulas: list[str], shared: bool = False):
    """Column A holds 10, 20, 30 under a header in the table Κόστος; formulas are in column C."""
    with xlsxwriter.Workbook(path) as book:
        sheet = book.add_worksheet("Έξοδα")
        sheet.write_column("A2", [10, 20, 30])
        sheet.add_table("A1:A4", {"name": "Κόστος", "columns": [{"header": "Ποσό"}]})
        for row, formula in enumerate(formulas):
            sheet.write_formula(row, 2, formula, None, 0)
        for name, meaning in names.items():
            book.define_name(name, meaning)
    if shared:
        with zipfile.ZipFile(path) as package:
            parts = {name: package.read(name) for name in package.namelist()}
        text = parts["xl/worksheets/sheet1.xml"].decode()
        first, *others = (formula.removeprefix("=") for formula in formulas)
        text = text.replace(f"<f>{first}</f>", f'<f t="shared" ref="C1:C9" si="0">{first}</f>')
        for formula in others:
            text = text.replace(f"<f>{formula}</f>", '<f t="shared" si="0"/>')
        parts["xl/worksheets/sheet1.xml"] = text.encode()
        with zipfile.ZipFile(path, "w") as package:
            for name, data in parts.items():
                package.writestr(name, data)


@pytest.mark.parametrize(
    ("formulas", "shared", "expected"),
    [
        (["=SUM(Έσοδα)", "=έσοδα_επί_δύο", "=Έξοδα!Τοπικό+1"], False, ["60", "120", "11"]),
        (["=SUM(Κόστος[Ποσό])"], False, ["60"]),
        (["=A2*2", "=A3*2", "=A4*2"], True, ["20", "40", "60"]),
    ],
)
def test_names_tables_and_shared_formulas_are_calculated(
    tmp_path, real_calculator, formulas, shared, expected
):
    names = {
        "Έσοδα_επί_δύο": "=SUM(Έσοδα)*2",
        "Έσοδα": "=Έξοδα!$A$2:$A$4",
        "Έξοδα!Τοπικό": "=Έξοδα!$A$2",
    }
    _workbook_with_names(tmp_path / "source.xlsx", names, formulas, shared)
    result = calculate(tmp_path)
    assert result["calculation"]["state"] == "passed"
    assert [item["value"] for item in result["calculation"]["results"]] == expected
    with zipfile.ZipFile(tmp_path / "source.xlsx") as before:
        with zipfile.ZipFile(tmp_path / "calculated.xlsx") as after:
            assert before.read("xl/workbook.xml") == after.read("xl/workbook.xml")


def test_names_that_lead_outside_the_workbook_stay_refused():
    from lxml import etree

    workbook = etree.fromstring(
        f'<workbook xmlns="{NS}"><definedNames>'
        '<definedName name="Τοπικό">Φύλλο1!$A$1</definedName>'
        '<definedName name="Έξω">[1]Φύλλο1!$A$1</definedName>'
        "<definedName name=\"Κανάλι\">cmd|' /c calc'!A0</definedName>"
        '<definedName name="Μέσω">Έξω*2</definedName>'
        '<definedName name="Χαμένο">#REF!</definedName>'
        '<definedName name="Διπλό">Φύλλο1!$A$1</definedName>'
        '<definedName name="Διπλό" localSheetId="0">[1]Φύλλο1!$A$1</definedName>'
        "</definedNames></workbook>"
    )
    names = sheets.local_names(workbook, [])
    assert names == {"τοπικό"}
    assert sheets._formula("=SUM(ΤΟΠΙΚΌ)", names)
    for formula in ("=Έξω", "=Μέσω", "=Κανάλι", "=[1]Φύλλο1!A1", "=Τοπικό+Πίνακας[Στήλη]"):
        with pytest.raises(sheets.UnsupportedFormula):
            sheets._formula(formula, names)


def test_formulas_the_check_cannot_take_are_not_called_wrong(tmp_path, monkeypatch):
    # LibreOffice is never started: the formulas are read before that.
    monkeypatch.setattr("alysis_code.office.calculation.renderer_path", lambda: "unused")
    monkeypatch.setattr(
        "alysis_code.artifact_checks.office_capability_status",
        lambda: {"calculation": {"state": "configured"}, "preview": {"state": "unavailable"}},
    )
    with xlsxwriter.Workbook(tmp_path / "πίνακες.xlsx") as book:
        sheet = book.add_worksheet()
        sheet.write_column("A1", [1, 2, 3])
        sheet.write_array_formula("B1:B3", "{=A1:A3*2}")
    report = ArtifactChecks(tmp_path).check("πίνακες.xlsx")
    check = next(item for item in report["items"] if item["id"] == "calculation")
    assert check["status"] == "not_checked"
    assert "keep the formulas" in check["detail"]


@pytest.mark.parametrize("saved_by_its_program", [True, False])
def test_a_function_the_calculator_does_not_know_is_no_failed_check(
    tmp_path, real_calculator, saved_by_its_program
):
    path = tmp_path / "τιμές.xlsx"
    with xlsxwriter.Workbook(path) as book:
        sheet = book.add_worksheet()
        sheet.write("A1", 5)
        sheet.write_formula("B1", "=_xlfn.FUTUREFUNCTION(A1)", None, 41)
    if saved_by_its_program:
        calculated_by_its_program(path)
    report = ArtifactChecks(tmp_path).check("τιμές.xlsx")
    check = next(item for item in report["items"] if item["id"] == "calculation")
    assert check["status"] == "not_checked"
    assert "FUTUREFUNCTION" in check["detail"] and "keep the formulas" in check["detail"]


@pytest.mark.parametrize("saved_by_its_program", [True, False])
def test_a_function_the_calculator_does_not_know_hides_no_error_elsewhere(
    tmp_path, real_calculator, saved_by_its_program
):
    path = tmp_path / "Preise.xlsx"
    with xlsxwriter.Workbook(path) as book:
        sheet = book.add_worksheet("Preise")
        sheet.write_row("A1", [5, 0])
        sheet.write_formula("C1", "=_xlfn.FUTUREFUNCTION(A1)", None, 41)
        sheet.write_formula("D1", "=A1/B1", None, "#DIV/0!" if saved_by_its_program else 0)
    if saved_by_its_program:
        calculated_by_its_program(path)
    report = ArtifactChecks(tmp_path).check("Preise.xlsx")
    check = next(item for item in report["items"] if item["id"] == "calculation")
    # An error saved in the file is one for everybody; one that only shows here is named.
    assert check["status"] == ("failed" if saved_by_its_program else "not_checked")
    assert "FUTUREFUNCTION" in check["detail"] and "Preise!D1 #DIV/0!" in check["detail"]
    assert "nothing against" not in check["detail"]


def calculated_by_its_program(path):
    """Leave out the note that a program without a calculator puts in for its placeholders."""
    with zipfile.ZipFile(path) as package:
        parts = {name: package.read(name) for name in package.namelist()}
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b' fullCalcOnLoad="1"', b"")
    with zipfile.ZipFile(path, "w") as package:
        for part, data in parts.items():
            package.writestr(part, data)


def test_a_function_the_calculator_does_not_know_never_replaces_a_good_result(
    tmp_path, real_calculator
):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        sheet = book.add_worksheet("Τιμές")
        sheet.write_row("A1", ["Ποσό", 5])
        sheet.write_formula("C1", "=_xlfn.FUTUREFUNCTION(B1)", None, 41)
        sheet.write_formula("D1", "=B1*2", None, 10)
        sheet.autofilter("A1:B1")
    calculated_by_its_program(tmp_path / "source.xlsx")
    with pytest.raises(ValueError, match="doesn't know a function or name in Τιμές!C1"):
        calculate(tmp_path)
    assert not (tmp_path / "calculated.xlsx").exists()

    def edit(output, *changes):
        digest = hashlib.sha256((tmp_path / "source.xlsx").read_bytes()).hexdigest()
        spec = {
            "expected_source_sha256": digest,
            "changes": [{"sheet": "Τιμές", **change} for change in changes],
        }
        (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        return run_operation(
            tmp_path,
            {"action": "edit", "source": "source.xlsx", "spec": "spec.json", "output": output},
            read_guard=lambda _path: None,
            write_guard=lambda _path: None,
        )

    result = edit("b.xlsx", {"cell": "B1", "value": 6})
    assert result["calculation"]["state"] == "unavailable"
    with closing(openpyxl.load_workbook(tmp_path / "b.xlsx", data_only=True)) as saved:
        assert saved.active["C1"].value is None
    # A new formula with a slip in it is the edit's own mistake, and is still reported as one.
    wrong = edit("c.xlsx", {"cell": "C1", "formula": "=SUMM(B1)"})
    assert wrong["calculation"]["errors"][0]["value"] == "#NAME?"


def test_text_a_formula_copes_with_is_not_called_an_error(tmp_path, real_calculator):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        sheet = book.add_worksheet("Τιμές")
        sheet.write_row("A1", ["Ποσό", "δεν υπάρχει"])
        sheet.write_row("A2", ["Μισθός", 4])
    digest = hashlib.sha256((tmp_path / "source.xlsx").read_bytes()).hexdigest()
    spec = {
        "expected_source_sha256": digest,
        "changes": [
            {"sheet": "Τιμές", "range": "C1:C2", "formula": '=IFERROR(B1*2,"")'},
            {"sheet": "Τιμές", "cell": "D1", "formula": "=B1*2"},
        ],
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    result = run_operation(
        tmp_path,
        {"action": "edit", "source": "source.xlsx", "spec": "spec.json", "output": "b.xlsx"},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )
    [said] = result["check_before_answering"]
    assert said.startswith("1 of the formulas") and "D1" in said and "C1" not in said


@pytest.mark.parametrize("formula", ["=IFERROR(_xlfn.NEWER(B1),0)", "=_xlfn.NEWER(B1)"])
def test_a_function_the_calculator_does_not_know_is_not_hidden_and_not_forgotten(
    tmp_path, real_calculator, formula
):
    with xlsxwriter.Workbook(tmp_path / "source.xlsx") as book:
        sheet = book.add_worksheet("Έξοδα")
        sheet.write_row("A1", ["Ποσό newer(x)", 5])
        sheet.write_formula("C1", formula, None, 41)
        sheet.write_formula("D1", "=C1*2", None, 82)
    calculated_by_its_program(tmp_path / "source.xlsx")

    def edit(source, output, change, saved_here=False):
        digest = hashlib.sha256((tmp_path / source).read_bytes()).hexdigest()
        spec = {"expected_source_sha256": digest, "changes": [{"sheet": "Έξοδα", **change}]}
        (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        result = run_operation(
            tmp_path,
            {"action": "edit", "source": source, "spec": "spec.json", "output": output},
            read_guard=lambda _path: None,
            write_guard=lambda _path: None,
            saved_here={source: digest}.get if saved_here else None,
        )
        with closing(openpyxl.load_workbook(tmp_path / output, data_only=True)) as saved:
            return (
                result["calculation"]["state"],
                saved.active["C1"].value,
                saved.active["D1"].value,
            )

    # A change elsewhere keeps the results its program had saved.
    note = {"cell": "A3", "value": "σημείωση"}
    assert edit("source.xlsx", "b.xlsx", note) == ("passed", 41, 82)
    # They count again in the file saved here, and in no other one that wants to be calculated.
    assert edit("b.xlsx", "c.xlsx", {"cell": "A4", "value": 1}, True) == ("passed", 41, 82)
    assert edit("b.xlsx", "d.xlsx", {"cell": "A4", "value": 1}) == ("unavailable", None, None)
    assert edit("b.xlsx", "e.xlsx", {"cell": "B1", "value": 1}, True) == ("unavailable", None, None)


def test_a_column_name_with_brackets_is_no_unknown_function():
    from alysis_code.office.calculation import _unknown_functions

    for formula in ("SUM(T[net(eur)])", "SUM(T[[#All],[ποσό(eur)]])", "'net(a)'!A1", '"x(y)"&A1'):
        assert _unknown_functions(formula) == {}
    assert _unknown_functions("IFERROR(_xlfn._xlws.sort(T[net(eur)]),summ(A1))") == {
        "sort": True,
        "summ": False,
    }


@pytest.mark.parametrize(
    ("sheets", "shown"),
    [
        # Rows on each sheet, about 50 to a page; the pages whose pictures come along.
        ({"Πωλήσεις": 260, "Σύνολα": 5}, [1, 2, -1]),
        ({"Data": 260}, [1, 2, 3]),
        ({"一月": 120, "二月": 120, "三月": 120, "合计": 3}, ["一月", "二月", "合计"]),
        ({"A": 3, "B": 3}, [1, 2]),
    ],
)
def test_the_pictures_of_a_checked_workbook_show_each_sheet(
    tmp_path, real_calculator, sheets, shown
):
    with xlsxwriter.Workbook(tmp_path / "book.xlsx") as book:
        for name, rows in sheets.items():
            sheet = book.add_worksheet(name)
            for row in range(rows):
                sheet.write_row(row, 0, [f"{name} {row}", row])

    def view_together(paths):
        return "delivery", paths

    report = ArtifactChecks(tmp_path).check("book.xlsx")
    starts = {entry["sheet"]: entry["page"] for entry in report["sheetPages"]}
    assert list(starts) == list(sheets)
    pages = [page["image"] for page in report["preview"]["pages"]]
    result = show_first_pages(report, SimpleNamespace(view_together=view_together))
    wanted = [starts.get(page, page) for page in shown]
    assert result["pagesShown"] == [pages[page - 1 if page > 0 else page] for page in wanted]
