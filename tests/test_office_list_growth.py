"""Rows written directly below a list belong to it: to its filter, rules, names, charts and print."""

from __future__ import annotations

import hashlib
import json
import zipfile

import pytest
import xlsxwriter
from lxml import etree
from openpyxl import load_workbook

from alysis_code.office import edit_review, list_growth
from alysis_code.office.operations import run_operation

SHEET = "Μέλη '26"
HERE = "'Μέλη ''26'!"


@pytest.fixture(autouse=True)
def _no_calculator(monkeypatch, tmp_path):
    monkeypatch.setenv("ALYSIS_OFFICE_SOFFICE", str(tmp_path / "missing"))


def _members(folder, *, title=False, total="", rows=4, more=lambda book, sheet, first, last: None):
    """A list of members with a filter, a colour rule and a drop-down, as people have them."""
    with xlsxwriter.Workbook(folder / "Μέλη.xlsx") as book:
        sheet = book.add_worksheet(SHEET)
        first = 2 if title else 1
        if title:
            sheet.write("A1", "Mitglieder 2026")
        sheet.write_row(first - 1, 0, ["Name", "Ort", "Status", "Bezahlt"])
        last = first + rows
        for number, name in enumerate(["Άννα", "Βασίλης", "Zoë", "Émile"][:rows]):
            sheet.write_row(first + number, 0, [name, "Αθήνα", "ενεργό", 10 + number * 7])
        if total == "formula":
            sheet.write_row(last, 0, ["Summe"])
            sheet.write_formula(last, 3, f"=SUM(D{first + 1}:D{last})")
        if total == "number":
            sheet.write_row(last, 0, ["Summe", "", "", sum(10 + n * 7 for n in range(rows))])
        red = book.add_format({"bg_color": "#FFC7CE"})
        sheet.autofilter(first - 1, 0, last - 1, 3)
        sheet.conditional_format(
            first, 3, last - 1, 3, {"type": "cell", "criteria": "==", "value": 0, "format": red}
        )
        sheet.data_validation(
            first, 2, last - 1, 2, {"validate": "list", "source": ["ενεργό", "ανενεργό"]}
        )
        more(book, sheet, first + 1, last)
    return first, last


def _edit(folder, changes):
    source = folder / "Μέλη.xlsx"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    changes = [{"sheet": SHEET, **change} for change in changes]
    spec = json.dumps({"expected_source_sha256": digest, "changes": changes})
    arguments = {"action": "edit", "source": source.name, "spec": spec, "output": "νέο.xlsx"}
    (folder / "νέο.xlsx").unlink(missing_ok=True)
    result = run_operation(folder, arguments, read_guard=str, write_guard=str)
    grown = {one["what"]: one["range"] for one in result["details"].get("extended_ranges", ())}
    return result, grown, load_workbook(folder / "νέο.xlsx")


def _row(row, name="Ωμέγα", paid=0):
    values = {"A": name, "B": "Köln", "C": "ενεργό", "D": paid}
    return [{"cell": f"{column}{row}", "value": value} for column, value in values.items()]


def _ranges(sheet):
    [rule] = sheet.conditional_formatting
    [entered] = sheet.data_validations.dataValidation
    return sheet.auto_filter.ref, str(rule.sqref), str(entered.sqref)


@pytest.mark.parametrize("title", [False, True])
def test_filter_colour_rule_and_drop_down_take_new_rows_along(tmp_path, title):
    first, last = _members(tmp_path, title=title)
    result, grown, new = _edit(tmp_path, _row(last + 1) + _row(last + 2, "Ypsilon", 3))
    assert _ranges(new[SHEET]) == (
        f"A{first}:D{last + 2}",
        f"D{first + 1}:D{last + 2}",
        f"C{first + 1}:C{last + 2}",
    )
    assert set(grown) == {"filter", "conditional format", "drop-down list"}
    assert "check_before_answering" not in result
    with zipfile.ZipFile(tmp_path / "νέο.xlsx") as saved:
        assert f"$A${first}:$D${last + 2}" in saved.read("xl/workbook.xml").decode()


@pytest.mark.parametrize("total", ["formula", "number"])
def test_rows_written_where_the_total_stood_join_and_the_moved_total_does_not(tmp_path, total):
    _, last = _members(tmp_path, total=total)
    amounts = [10, 17, 24, 31, 0, 3]
    moved = {"formula": {"formula": "=SUM(D2:D7)"}, "number": {"value": sum(amounts)}}[total]
    changes = [
        *_row(last + 1),
        *_row(last + 2, "Ypsilon", 3),
        {"cell": "A8", "value": "Summe"},
        {"cell": "D8", **moved},
    ]
    result, _, new = _edit(tmp_path, changes)
    assert _ranges(new[SHEET]) == ("A1:D7", "D2:D7", "C2:C7")
    assert "check_before_answering" not in result


def test_a_new_total_or_a_note_below_a_list_changes_nothing(tmp_path):
    _members(tmp_path)
    same = ("A1:D5", "D2:D5", "C2:C5")
    totals = [{"cell": "A6", "value": "Summe"}, {"cell": "D6", "formula": "=SUM(D2:D5)"}]
    result, grown, new = _edit(tmp_path, totals)
    assert _ranges(new[SHEET]) == same and not grown
    assert "check_before_answering" not in result
    _, grown, new = _edit(tmp_path, [{"cell": "A6", "value": "Stand: März"}])
    assert _ranges(new[SHEET]) == same and not grown
    _, grown, new = _edit(tmp_path, _row(5, "Άλλος"))
    assert _ranges(new[SHEET]) == same and not grown


def test_a_range_over_a_part_of_the_list_stays_and_is_named(tmp_path):
    def more(book, sheet, first, last):
        book.define_name("Τέλος", f"={HERE}$D${last - 1}:$D${last}")
        book.define_name("Προμήθεια", f"={HERE}$D${last}")
        sheet.conditional_format(last - 2, 1, last - 1, 1, {"type": "blanks"})

    _, last = _members(tmp_path, more=more)
    result, grown, new = _edit(tmp_path, _row(last + 1))
    names = new.defined_names
    assert names["Τέλος"].value == f"{HERE}$D$4:$D$5"
    assert names["Προμήθεια"].value == f"{HERE}$D$5"
    assert "B4:B5" in {str(rule.sqref) for rule in new[SHEET].conditional_formatting}
    assert new[SHEET].auto_filter.ref == "A1:D6" and "name Τέλος" not in grown
    [said] = result["check_before_answering"]
    assert "the name Τέλος" in said and f"conditional format of {SHEET}!B4:B5" in said
    assert "Προμήθεια" not in said


def test_names_charts_other_sheets_and_the_print_area_take_new_rows_along(tmp_path):
    def more(book, sheet, first, last):
        amounts = f"{HERE}$D${first}:$D${last}"
        names = f"{HERE}$A${first}:$A${last}"
        book.define_name("Ποσά", f"={amounts}")
        sheet.print_area(0, 0, last - 1, 3)
        sheet.conditional_format(
            first - 1,
            0,
            last - 1,
            0,
            {"type": "formula", "criteria": f"=COUNTIF($A${first}:$A${last},$A{first})>1"},
        )
        chart = book.add_chart({"type": "column"})
        chart.add_series(
            {"name": f"={HERE}$D$1", "categories": f"={names}", "values": f"={amounts}"}
        )
        chart.set_title({"name": "Zahlungen"})
        other = book.add_worksheet("Übersicht")
        other.insert_chart("D2", chart)
        other.data_validation("A1", {"validate": "list", "source": f"={names}"})

    _, last = _members(tmp_path, more=more)
    result, grown, new = _edit(tmp_path, _row(last + 1, paid=5))
    assert new.defined_names["Ποσά"].value == f"{HERE}$D$2:$D$6"
    assert new[SHEET].print_area == f"{HERE}$A$1:$D$6"
    [entered] = new["Übersicht"].data_validations.dataValidation
    assert entered.formula1 == f"{HERE}$A$2:$A$6"
    formulas = [
        rule.formula[0]
        for area in new[SHEET].conditional_formatting
        for rule in area.rules
        if "COUNTIF" in rule.formula[0]
    ]
    assert formulas == ["COUNTIF($A$2:$A$6,$A2)>1"]
    with zipfile.ZipFile(tmp_path / "νέο.xlsx") as saved:
        chart = etree.fromstring(saved.read("xl/charts/chart1.xml"))
    texts = [node.text for node in chart.iter("{*}f")]
    assert texts == [f"{HERE}$D$1", f"{HERE}$A$2:$A$6", f"{HERE}$D$2:$D$6"]
    amounts = next(chart.iter("{*}numCache"))
    assert amounts.find("{*}ptCount").get("val") == "5"
    assert [node.text for node in amounts.iter("{*}v")][-1] == "5"
    assert {"name Ποσά", "print area", "chart Zahlungen"} <= set(grown)
    assert "check_before_answering" not in result


def test_a_printed_list_prints_its_new_rows_and_their_total(tmp_path):
    with xlsxwriter.Workbook(tmp_path / "Μέλη.xlsx") as book:
        sheet = book.add_worksheet(SHEET)
        for row, values in enumerate([["Name", "Betrag"], ["Άννα", 3], ["Zoë", 4]]):
            sheet.write_row(row, 0, values)
        sheet.print_area("A1:B3")
    changes = [
        {"cell": "A4", "value": "Émile"},
        {"cell": "B4", "value": 9},
        {"cell": "A5", "value": "Summe"},
        {"cell": "B5", "formula": "=SUM(B2:B4)"},
    ]
    _, grown, new = _edit(tmp_path, changes)
    assert new[SHEET].print_area == f"{HERE}$A$1:$B$5"
    assert "print area" in grown


def test_a_rule_never_grows_over_the_cells_of_another(tmp_path):
    def more(book, sheet, first, last):
        sheet.data_validation(last, 2, last + 9, 2, {"validate": "any", "input_title": "Neu"})

    _members(tmp_path, more=more)
    _, _, new = _edit(tmp_path, _row(6))
    found = {str(rule.sqref) for rule in new[SHEET].data_validations.dataValidation}
    assert found == {"C2:C5", "C6:C15"}
    assert new[SHEET].auto_filter.ref == "A1:D6"


def test_a_rule_kept_in_an_extension_of_the_sheet_grows_in_both_places(tmp_path):
    def more(book, sheet, first, last):
        sheet.conditional_format(
            first - 1, 3, last - 1, 3, {"type": "data_bar", "data_bar_2010": True}
        )

    _members(tmp_path, more=more)
    _edit(tmp_path, _row(6))
    with zipfile.ZipFile(tmp_path / "νέο.xlsx") as saved:
        sheet = etree.fromstring(saved.read("xl/worksheets/sheet1.xml"))
    assert [node.text for node in sheet.iter("{*}sqref")] == ["D2:D6"]
    assert {node.get("sqref") for node in sheet.iter("{*}conditionalFormatting")} - {None} == {
        "D2:D6"
    }


def test_a_list_that_ends_with_its_total_keeps_it_as_its_end(tmp_path):
    with xlsxwriter.Workbook(tmp_path / "Μέλη.xlsx") as book:
        sheet = book.add_worksheet(SHEET)
        for row, values in enumerate([["Name", "Betrag"], ["Άννα", 3], ["Zoë", 4]]):
            sheet.write_row(row, 0, values)
        sheet.write_row("A4", ["Summe", "=SUM(B2:B3)"])
        sheet.conditional_format("B2:B4", {"type": "blanks"})
    changes = [
        {"cell": "A4", "value": "Émile"},
        {"cell": "B4", "value": 9},
        {"cell": "A5", "value": "Summe"},
        {"cell": "B5", "formula": "=SUM(B2:B4)"},
    ]
    _, grown, _ = _edit(tmp_path, changes)
    assert grown == {"conditional format": "B2:B5"}


def test_a_protected_sheet_keeps_the_rules_of_its_owner(tmp_path):
    def more(book, sheet, first, last):
        sheet.protect()
        sheet.set_row(last, None, book.add_format({"locked": False}))

    _members(tmp_path, more=more)
    result, grown, new = _edit(tmp_path, _row(6))
    assert _ranges(new[SHEET]) == ("A1:D5", "D2:D5", "C2:C5") and not grown
    [said] = result["check_before_answering"]
    assert f"the filter of {SHEET}!A1:D5" in said and "tell the person" in said


def test_a_pivot_tables_data_is_named_as_it_is_written(tmp_path):
    space = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as made:
        made.writestr(
            "xl/pivotCache/pivotCacheDefinition1.xml",
            f'<pivotCacheDefinition xmlns="{space}"><cacheSource type="worksheet">'
            f'<worksheetSource ref="A1:D5" sheet="{SHEET}"/></cacheSource></pivotCacheDefinition>',
        )
    sources = edit_review._pivot_sources((tmp_path / "a.zip").read_bytes())
    assert sources == [f"{HERE}A1:D5"]
    assert list(edit_review._ranges(sources[0], "")) == [(SHEET.casefold(), (1, 1, 4, 5))]


def _table(folder, rows, *, more=lambda book, sheet: None):
    with xlsxwriter.Workbook(folder / "Μέλη.xlsx") as book:
        sheet = book.add_worksheet(SHEET)
        for number, values in enumerate(rows):
            sheet.write_row(number, 0, values)
        sheet.autofilter(0, 0, len(rows) - 1, len(rows[0]) - 1)
        more(book, sheet)


def _cells(row, *values):
    return [
        {"cell": f"{column}{row}", "value": value}
        for column, value in zip("ABCD", values, strict=False)
        if value is not None
    ]


NUMBERED = [["Nr", "Name", "Betrag"], [1, "Άννα", 10], [2, "Zoë", 25]]
NAMED_NUMBERS = [["Nr", "Name"], [1, "Άννα"], [2, "Zoë"]]
HOURS = [["Tag", "Std"], ["Mo", 4], ["Di", 4]]


@pytest.mark.parametrize(
    ("rows", "added", "end"),
    [
        (NUMBERED, [(3, "Émile", 50)], 4),
        (NUMBERED, [(3, "Émile", 35)], 4),
        (NUMBERED, [(3, "Émile", 50), (4, "Ωμέγα", 1), (5, "Böll", 2)], 6),
        (NAMED_NUMBERS, [(3, "Émile")], 4),
        (HOURS, [("Mi", 7), ("Summe", 15)], 4),
        (NUMBERED, [("Summe", None, 35)], 3),
    ],
)
def test_a_number_that_is_the_sum_by_chance_makes_no_total(tmp_path, rows, added, end):
    _table(tmp_path, rows)
    first = len(rows) + 1
    changes = [change for at, row in enumerate(added) for change in _cells(first + at, *row)]
    _, _, new = _edit(tmp_path, changes)
    assert new[SHEET].auto_filter.ref == f"A1:{'ABC'[len(rows[0]) - 1]}{end}"


@pytest.mark.parametrize(
    "amounts",
    [
        lambda row: (row % 97 + 1, row % 89 + 1),
        lambda row: (0, 0) if row % 2 else (row % 97 + 1, row % 89 + 1),
        # Money in and money out: each row has one of the two.
        lambda row: (row % 97 + 1, None) if row % 2 else (None, row % 89 + 1),
        lambda row: ("–", row % 97 + 1) if row % 3 else (row % 97 + 1, "–"),
    ],
)
def test_more_new_rows_are_no_more_work_for_each(amounts):
    looked_at = 0

    def end(rows):
        nonlocal looked_at
        looked_at = 0

        def now(row, column):
            nonlocal looked_at
            looked_at += 1
            if row < 1 or row > 4 + rows or column > 3:
                return None
            if row == 1:
                return ("Tag", "Soll", "Haben")[column - 1]
            return (f"T{row}", *amounts(row))[column - 1]

        def written(row, column):
            return 4 < row <= 4 + rows and column <= 3

        def before(row, column):
            return None if written(row, column) else now(row, column)

        lists = list_growth.Lists("K", before, now, written, lambda row, column: False)
        return lists.end((1, 1, 3, 4)), looked_at

    last, few = end(100)
    assert last == 104
    last, many = end(400)
    assert last == 404 and many <= 5 * few


@pytest.mark.parametrize(
    ("changes", "end"),
    [
        ([*_cells(4, "Mi", 3), *_cells(5, "Stand: März")], 4),
        ([*_cells(4, "Mi", 3), *_cells(5, "Do", 9), *_cells(6, "Stand: März")], 5),
        # Written over, changed, or no more than another row.
        (_cells(4, "Mi", 3), 3),
        ([*_cells(4, "Mi", 3), *_cells(5, "Stand: April")], 3),
    ],
)
def test_rows_written_where_a_note_stood_join_when_it_moved_down(tmp_path, changes, end):
    _table(tmp_path, HOURS, more=lambda book, sheet: sheet.write("A4", "Stand: März"))
    result, _, new = _edit(tmp_path, changes)
    assert new[SHEET].auto_filter.ref == f"A1:B{end}"
    # What moved down is no new row that a range leaves out.
    assert end == 3 or "check_before_answering" not in result


def test_a_row_put_between_others_does_not_stretch_a_range_over_a_part(tmp_path):
    _table(tmp_path, HOURS, more=lambda book, sheet: sheet.write_row("A4", ["Mi", 5]))
    _, _, new = _edit(tmp_path, [*_cells(4, "Neu", 3), *_cells(5, "Mi", 5)])
    assert new[SHEET].auto_filter.ref == "A1:B3"


@pytest.mark.parametrize(
    "added",
    [
        [("Mi", 8)],
        [("Mi", 8), ("Do", 3)],
        [("Summe", 8), ("Stand heute", None)],
        [("Summe", 8), ("MwSt", 1.52), ("Gesamt", 9.52)],
    ],
)
def test_a_row_that_may_be_a_total_stays_out_and_is_named(tmp_path, added):
    _table(tmp_path, HOURS)
    changes = [change for at, row in enumerate(added) for change in _cells(4 + at, *row)]
    result, _, new = _edit(tmp_path, changes)
    assert new[SHEET].auto_filter.ref == "A1:B3"
    assert f"the filter of {SHEET}!A1:B3" in result["check_before_answering"][0]


def _watched(book, sheet):
    """A name, a chart and a drop-down on the list of ``_table``, beside its filter."""
    rows = sheet.dim_rowmax + 1
    book.define_name("Ποσά", f"={HERE}$B$2:$B${rows}")
    sheet.data_validation(1, 2, rows - 1, 2, {"validate": "list", "source": ["offen", "fertig"]})
    chart = book.add_chart({"type": "column"})
    chart.add_series({"values": f"={HERE}$B$2:$B${rows}"})
    chart.set_title({"name": "Zahlungen"})
    sheet.insert_chart("H2", chart)


def _tasks(*numbers, first=1):
    return [(f"Έργο {first + at}", number, "offen") for at, number in enumerate(numbers)]


def _ends(sheet, book):
    [entered] = sheet.data_validations.dataValidation
    return sheet.auto_filter.ref, str(entered.sqref), book.defined_names["Ποσά"].value


@pytest.mark.parametrize(
    ("old", "added", "end"),
    [
        ([1, 2], _tasks(1, 4, 5), 4),
        ([5, 5, 5], _tasks(2, 17, 3), 5),
        ([1, 1], _tasks(1, 3), 4),
        # A row that isn't filled in yet, with more rows below it.
        ([4, 9], [("Mi", 3, "offen"), ("Do", None, None), ("Fr", 5, "offen")], 4),
    ],
)
def test_new_rows_left_out_below_others_that_joined_are_named(tmp_path, old, added, end):
    _table(tmp_path, [("Name", "Zahl", "Status"), *_tasks(*old)], more=_watched)
    changes = [change for at, row in enumerate(added) for change in _cells(len(old) + 2 + at, *row)]
    result, _, new = _edit(tmp_path, changes)
    ranges = (f"A1:C{end}", f"C2:C{end}", f"{HERE}$B$2:$B${end}")
    assert _ends(new[SHEET], new) == ranges
    [said] = result["check_before_answering"]
    assert f"from row {end + 1} on {SHEET}" in said
    for one in ("the name Ποσά", f"the filter of {SHEET}!A1:C{end}", "the chart Zahlungen"):
        assert one in said


@pytest.mark.parametrize(("first", "end"), [(15, 4), (2, 5)])
def test_new_rows_are_named_where_a_typed_total_stood(tmp_path, first, end):
    def more(book, sheet):
        sheet.write_row("A5", ["Σύνολο", 15])
        book.define_name("Τέλος", f"={HERE}$B$3:$B$4")

    _table(tmp_path, [("Name", "Zahl"), ("α", 5), ("β", 5), ("γ", 5)], more=more)
    numbers = [first, 15 + first if first < 15 else 4, 3]
    rows = [*((f"neu {at}", number) for at, number in enumerate(numbers)), ("Σύνολο", 99)]
    changes = [change for at, row in enumerate(rows) for change in _cells(5 + at, *row)]
    result, _, new = _edit(tmp_path, changes)
    assert new[SHEET].auto_filter.ref == f"A1:B{end}"
    [said] = result["check_before_answering"]
    assert f"from row {end + 1} on {SHEET}" in said and "the filter of" in said
    assert "the name Τέλος" in said


@pytest.mark.parametrize("total", ["=SUM(B2:B7)", f"=AVERAGE({HERE}$B$1:$B$7)"])
def test_a_row_that_a_total_below_it_adds_up_is_no_total(tmp_path, total):
    _table(tmp_path, [("Name", "Zahl", "Status"), *_tasks(5, 5, 5)], more=_watched)
    rows = _tasks(2, 17, 3, first=4)
    changes = [change for at, row in enumerate(rows) for change in _cells(5 + at, *row)]
    changes += [{"cell": "A8", "value": "Σύνολο"}, {"cell": "B8", "formula": total}]
    result, _, new = _edit(tmp_path, changes)
    assert _ends(new[SHEET], new) == ("A1:C7", "C2:C7", f"{HERE}$B$2:$B$7")
    assert "check_before_answering" not in result


def test_a_total_changed_in_its_place_is_no_new_row(tmp_path):
    old = [("Name", "Zahl"), ("α", 5), ("β", 5)]
    _table(tmp_path, old, more=lambda book, sheet: sheet.write_row("A4", ["Σύνολο", 9]))
    result, _, new = _edit(tmp_path, _cells(4, "Gesamt", 10))
    assert new[SHEET].auto_filter.ref == "A1:B3"
    assert "check_before_answering" not in result


def test_what_holds_the_only_row_a_list_had_is_named(tmp_path):
    def more(book, sheet):
        book.define_name("Ποσά", f"={HERE}$B$2")
        chart = book.add_chart({"type": "column"})
        chart.add_series({"values": f"={HERE}$B$2:$B$2"})
        chart.set_title({"name": "Zahlungen"})
        sheet.insert_chart("E2", chart)

    _table(tmp_path, [["Name", "Betrag"], ["Άννα", 3]], more=more)
    result, _, new = _edit(tmp_path, _cells(3, "Zoë", 9))
    assert new[SHEET].auto_filter.ref == "A1:B3"
    [said] = result["check_before_answering"]
    assert "the name Ποσά" in said and "the chart Zahlungen" in said


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_a_wish_to_print_the_new_rows_is_no_reason_to_refuse_an_edit(tmp_path, kept_in_place):
    def more(book, sheet):
        if kept_in_place:
            sheet.conditional_format("B2:B3", {"type": "blanks"})

    _table(tmp_path, HOURS, more=more)
    wish = {"extend_print_area": "A1:B4"}
    _, _, new = _edit(tmp_path, [*_cells(4, "Mi", 3), wish])
    assert new[SHEET]["B4"].value == 3 and not new[SHEET].print_area


def test_a_print_area_can_be_extended_beyond_its_list(tmp_path):
    def more(book, sheet):
        sheet.conditional_format("B2:B3", {"type": "blanks"})
        sheet.print_area("A1:B3")

    _table(tmp_path, HOURS, more=more)
    note = _cells(6, "Stand: März")
    for area, printed in [("A1:C6", "$A$1:$C$6"), ("A1:B4", "$A$1:$B$4")]:
        changes = [*_cells(4, "Mi", 3), *note, {"extend_print_area": area}]
        _, _, new = _edit(tmp_path, changes)
        assert new[SHEET].print_area == HERE + printed
    with pytest.raises(ValueError, match="whole original area"):
        _edit(tmp_path, [*note, {"extend_print_area": "A2:B6"}])


def _printed(folder, *, kept_in_place):
    def more(book, sheet):
        sheet.print_area("A1:B3")
        if kept_in_place:
            sheet.conditional_format("B2:B3", {"type": "blanks"})

    with xlsxwriter.Workbook(folder / "Μέλη.xlsx") as book:
        sheet = book.add_worksheet(SHEET)
        for number, values in enumerate([["Name", "Betrag"], ["Άννα", 100], ["Zoë", 200]]):
            sheet.write_row(number, 0, values)
        more(book, sheet)


@pytest.mark.parametrize("kept_in_place", [False, True])
def test_a_print_area_holds_what_was_asked_for_and_the_new_rows(tmp_path, kept_in_place):
    _printed(tmp_path, kept_in_place=kept_in_place)
    row = _cells(4, "Émile", 50)
    _, _, new = _edit(
        tmp_path, [*row, {"cell": "D1", "value": "Ort"}, {"extend_print_area": "A1:D3"}]
    )
    assert new[SHEET].print_area == f"{HERE}$A$1:$D$4"


@pytest.mark.parametrize("kept_in_place", [False, True])
@pytest.mark.parametrize("new_row", [False, True])
def test_tax_and_grand_total_are_printed_with_the_total(tmp_path, kept_in_place, new_row):
    _printed(tmp_path, kept_in_place=kept_in_place)
    net = 350 if new_row else 300
    rows = [("Émile", 50)] if new_row else []
    rows += [("Summe", net), ("MwSt", net * 0.19), ("Gesamt", net * 1.19)]
    changes = [change for at, row in enumerate(rows) for change in _cells(4 + at, *row)]
    _, _, new = _edit(tmp_path, [*changes, *_cells(4 + len(rows), "Stand: März")])
    assert new[SHEET].print_area == f"{HERE}$A$1:$B${3 + len(rows)}"
