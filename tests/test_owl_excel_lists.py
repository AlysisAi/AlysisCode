from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from openpyxl import Workbook
from openpyxl.styles import PatternFill

from alysis_code.acp.owl_files import OwlFileTools


@pytest.fixture
def owl(tmp_path):
    """The list tools of an owl to which the given sheets were sent as an Excel file."""

    def tools(sheets, name="Έσοδα.xlsx", change=None):
        book = Workbook()
        book.remove(book.active)
        for title, rows in sheets.items():
            sheet = book.create_sheet(title)
            for row in rows:
                sheet.append(row)
        if change:
            change(book)
        folder = tmp_path / ".alysis_files" / "aa"
        folder.mkdir(parents=True, exist_ok=True)
        book.save(folder / name)
        files = OwlFileTools(tmp_path)
        files.begin("juniper", {})
        assert name in files.context()
        return files.tools()

    return tools


def _group(tools, by, summed, **more):
    asked = {"name": "Έσοδα.xlsx", "groupColumn": by, "sumColumn": summed, **more}
    return tools["group_owl_csv"].run(asked)


def test_an_excel_list_longer_than_the_document_tools_take_is_added_up(owl):
    towns = ("Köln", "Αθήνα", "São Paulo")
    rows = [[towns[n % 3], datetime(2026, n % 12 + 1, 3), n + 0.125] for n in range(12_000)]
    tools = owl({"Umsatz": [["Umsatz 2026"], [], ["Stadt", "Datum", "Netto"], *rows]})
    read = tools["read_owl_csv"].run({"name": "Έσοδα.xlsx"})
    assert (read["columns"], read["rowCount"]) == (["Stadt", "Datum", "Netto"], 12_000)
    assert read["rows"][0] == ["Köln", "2026-01-03", "0.1250"]
    # The person's own file is changed by the document tools, not made anew from its rows.
    assert "document_operation" in read["to_change_this_file"]
    assert "to_save_these_rows" not in read
    result = _group(tools, "Stadt", "Netto")
    assert {row[0]: row[1] for row in result["rows"]} == {
        town: sum(n + 0.125 for n in range(at, 12_000, 3)) for at, town in enumerate(towns)
    }
    assert _group(tools, "Stadt", "Netto", dateColumn="Datum", per="month")["monthCount"] == 12


def test_another_sheet_is_read_by_its_name(owl):
    tools = owl({"Info": [["Bericht"]], "Kasse": [["Art", "€"], ["Brot", 3], ["Milch", 4]]})
    read = tools["read_owl_csv"].run({"name": "Έσοδα.xlsx"})
    assert read["rowCount"] == 2 and read["other_sheets"] == ["Info"]
    result = _group(tools, "Art", "€", sheet="kasse")
    assert result["total"] == 7
    refused = _group(tools, "Art", "€", sheet="Bank")["reason"]
    assert "Info, Kasse" in refused


def test_a_formula_without_a_result_is_never_taken_as_nothing(owl):
    tools = owl({"A": [["Art", "Summe"], ["Brot", 3], ["Milch", "=B2*2"]]})
    assert "not calculated" in _group(tools, "Art", "Summe")["reason"]


def test_the_sum_below_a_list_may_have_no_result_yet(owl):
    rows = [["Ort", "Netto"], ["Köln", 3], ["Bonn", 4]]
    result = _group(owl({"A": [*rows, ["Summe", "=SUM(B2:B3)"]]}), "Ort", "Netto")
    assert result["total"] == 7 and "no result yet" in result["sums_without_result"]
    assert "reason" in _group(owl({"A": [*rows, ["Rom", "=SUM(A2:B2)"]]}), "Ort", "Netto")


def test_working_hours_are_added_up(owl):
    worked = [timedelta(hours=7, minutes=30), timedelta(hours=26), timedelta(hours=-1, minutes=-10)]
    rows = [[name, time] for name, time in zip(("Εύα", "Jo", "Εύα"), worked, strict=True)]
    tools = owl({"A": [["Όνομα", "Ώρες"], *rows]})
    read = tools["read_owl_csv"].run({"name": "Έσοδα.xlsx"})
    assert [row[1] for row in read["rows"]] == ["7:30", "26:00", "-1:10"]
    result = _group(tools, "Όνομα", "Ώρες")
    assert {row[0]: row[1] for row in result["rows"]} == {"Jo": 26, "Εύα": pytest.approx(6 + 1 / 3)}
    assert result["unit"].startswith("hours")


def test_rows_are_counted_without_a_column_to_add_up(owl):
    towns = ["Κόρινθος"] * 3 + ["Bonn"] * 2
    tools = owl({"A": [["Name", "Ort"], *([f"N{n}", town] for n, town in enumerate(towns))]})
    result = tools["group_owl_csv"].run({"name": "Έσοδα.xlsx", "groupColumn": "Ort"})
    assert result["columns"] == ["Ort", "row count"]
    assert result["rows"] == [["Bonn", 2], ["Κόρινθος", 3]]
    assert result["rowCount"] == 5 and "total" not in result


def test_a_part_of_a_list_is_added_up(owl):
    rows = [
        ["Köln", "Bar", datetime(2025, 12, 31), 1],
        ["Köln", "Karte", datetime(2026, 1, 1), 2],
        ["Αθήνα", "Karte", datetime(2026, 6, 30), 4],
        ["Αθήνα", "Bar", datetime(2026, 7, 1), 8],
        ["Köln", "Bar", None, 16],
    ]
    tools = owl({"A": [["Ort", "Art", "Tag", "Netto"], *rows]})

    def sums(**more):
        result = _group(tools, "Ort", "Netto", **more)
        return {tuple(row[:-2]): row[-2] for row in result["rows"]}

    whole = {("Köln",): 19.0, ("Αθήνα",): 12.0}
    assert sums() == whole == sums(dateColumn="Tag")
    first_half = {"dateColumn": "Tag", "from": "2026-01-01", "to": "2026-06-30"}
    assert sums(**first_half) == {("Köln",): 2.0, ("Αθήνα",): 4.0}
    assert _group(tools, "Ort", "Netto", **first_half)["rows_left_out"] == 3
    assert sums(only={"Art": ["karte "]}) == {("Köln",): 2.0, ("Αθήνα",): 4.0}
    assert sums(only={"Art": "Bar", "Ort": ["Αθήνα"]}) == {("Αθήνα",): 8.0}
    assert sums(dateColumn="Tag", per="year") == {
        ("Köln", ""): 16.0,
        ("Köln", "2025"): 1.0,
        ("Köln", "2026"): 2.0,
        ("Αθήνα", "2026"): 12.0,
    }
    assert "Bar, Karte" in _group(tools, "Ort", "Netto", only={"Art": ["Scheck"]})["reason"]
    assert "dateColumn" in _group(tools, "Ort", "Netto", per="year")["reason"]
    assert "YYYY-MM-DD" in _group(tools, "Ort", "Netto", dateColumn="Tag", to="Juni")["reason"]


def test_a_list_without_rows_comes_to_nothing(owl):
    tools = owl({"A": [["Ort", "Netto"]]})
    assert _group(tools, "Ort", "Netto")["total"] == 0


def test_the_currency_a_column_shows_is_told(owl):
    def euros(book):
        for row in book["A"].iter_rows(min_row=2, min_col=2):
            row[0].number_format = '#,##0.00 "€"'

    tools = owl({"A": [["Art", "Preis"], ["Brot", 3.5], ["Milch", 4]]}, change=euros)
    assert tools["read_owl_csv"].run({"name": "Έσοδα.xlsx"})["currencies"] == {"Preis": "€"}


def test_a_damaged_excel_file_is_refused_in_plain_words(tmp_path):
    folder = tmp_path / ".alysis_files" / "aa"
    folder.mkdir(parents=True)
    (folder / "a.xlsx").write_bytes(b"PK\x03\x04 broken")
    files = OwlFileTools(tmp_path)
    files.begin("juniper", {})
    refused = files.tools()["read_owl_csv"].run({"name": "a.xlsx"})
    assert "damaged or have a password" in refused["reason"]


@pytest.mark.parametrize("encoding", ["utf-8", "cp1253"])
def test_a_csv_too_long_to_hand_over_is_read_from_the_folder(tmp_path, encoding):
    line = "Αθήνα;" + "σημείωση " * 20 + ";1,50\n"
    text = "Πόλη;Σχόλιο;Ποσό\n" + line * (2_200_000 // len(line.encode(encoding)))
    folder = tmp_path / ".alysis_files" / "aa"
    folder.mkdir(parents=True)
    (folder / "Έσοδα.csv").write_bytes(text.encode(encoding))
    files = OwlFileTools(tmp_path)
    upload = {"name": "Έσοδα.csv", "tooLarge": True}
    files.begin("juniper", {"alysis": {"owlFiles": [upload]}})
    asked = {"name": "Έσοδα.csv", "groupColumn": "Πόλη", "sumColumn": "Ποσό"}
    if encoding != "utf-8":
        assert "encoding" in files.tools()["read_owl_csv"].run({"name": "Έσοδα.csv"})["reason"]
        asked["encoding"] = encoding
    count = text.count("\n") - 1
    assert files.tools()["group_owl_csv"].run(asked)["rows"][0][:2] == ["Αθήνα", count * 1.5]
    # The next message has no file of its own.
    files.clear()
    files.begin("juniper", {})
    assert files.tools()["read_owl_csv"].run({"name": "Έσοδα.csv"})["rowCount"] == count


def test_an_excel_file_without_a_list_may_be_read_as_a_document_instead():
    from alysis_code.agent.owl_outcome_check import RefusedLists

    refused = RefusedLists()

    def step(tool, name, refusal=None):
        refused.record(
            call_id="1",
            tool=tool,
            arguments={"name": name},
            server=None,
            refusal=refusal,
            ok=refusal is None,
        )

    step("read_owl_csv", "Formular.xlsx", "no table")
    step("read_owl_csv", "a.csv", "no table")
    step("document_operation", "Formular.xlsx")
    assert [step.tool for step in refused.steps] == ["read_owl_csv"]
    assert "a.csv" in refused.steps[0].entry


def test_all_rows_are_added_up_together_or_by_month(owl):
    rows = [[datetime(2026, n % 3 + 1, 5), n] for n in range(1, 10)]
    tools = owl({"A": [["Tag", "Netto"], *rows]})

    def asked(**more):
        given = {"name": "Έσοδα.xlsx", "sumColumn": "Netto", **more}
        return tools["group_owl_csv"].run(given)

    months = asked(dateColumn="Tag", per="month")
    assert months["columns"] == ["Month", "Netto", "row count"]
    assert months["rows"] == [["2026-01", 18, 3], ["2026-02", 12, 3], ["2026-03", 15, 3]]
    assert months["monthCount"] == 3
    whole = asked(dateColumn="Tag", **{"from": "2026-02-01"})
    assert whole["rows"] == [["all", 27, 6]] and whole["total"] == 27


def test_a_name_joined_over_several_rows_counts_for_each_of_them(owl):
    def join(book):
        for cells in ("A2:A4", "A5:A6", "C2:C4"):
            book["A"].merge_cells(cells)

    rows = [
        ["Köln", "x", 6],
        [None, "y", None],
        [None, "z", None],
        ["Αθήνα", "x", 5],
        [None, "y", 7],
    ]
    tools = owl({"A": [["Ort", "Art", "Netto"], *rows]}, change=join)
    result = _group(tools, "Ort", "Netto")
    assert result["rows"] == [["Köln", 6, 3], ["Αθήνα", 12, 2]]
    assert "without_a_name" not in result
    # Without the joined cells nothing says to whom the rows belong.
    apart = _group(owl({"A": [["Ort", "Art", "Netto"], *rows]}), "Ort", "Netto")
    assert apart["without_a_name"].startswith("3 rows hold nothing in 'Ort'")


def test_a_heading_over_two_lines_and_coloured_empty_cells_do_no_harm(owl):
    def colour(book):
        for column in range(1, 400):
            book["A"].cell(1, column).fill = PatternFill("solid", fgColor="FF0000")

    tools = owl({"A": [["Ort", "Netto\n(EUR)"], ["Köln", 3], ["Bonn", 4]]}, change=colour)
    assert _group(tools, "Ort", "Netto (EUR)")["total"] == 7


def test_names_that_differ_only_in_capitals_are_one_group(owl):
    rows = [["Müller", 1], ["MÜLLER", 2], ["müller ", 3], ["Müller", 4], ["Ωμέγα", 5]]
    result = _group(owl({"A": [["Kunde", "Netto"], *rows]}), "Kunde", "Netto")
    assert result["rows"] == [["Müller", 10, 4], ["Ωμέγα", 5, 1]]
    assert result["capitals_ignored"] == "Counted together: Müller, MÜLLER, müller."


def test_whole_prices_may_end_in_a_dash(owl):
    rows = [["A", "12,-"], ["B", "4,-- €"], ["C", "-3,50"], ["D", "20,00-"]]
    assert _group(owl({"A": [["Art", "Preis"], *rows]}), "Art", "Preis")["total"] == -7.5
