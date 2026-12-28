from __future__ import annotations

import pytest

from alysis_code.acp.csv_table import csv_table
from alysis_code.owls_artifacts import OutputError

BANK = """"Kontonummer:";"DE12 3456 / Girokonto";

"Von:";"01.11.2026";
"Kontostand vom 30.11.2026:";"1.234,56 EUR";

"Buchungstag";"Buchungstext";"Empfänger";"Betrag (EUR)";"Notiz";
"02.11.2026";"Lastschrift";"Stadtwerke; Köln";"-84,10";"";
"03.11.2026";"Gutschrift";"Meyer, Eva";"1.250,00";"Miete";
"05.11.2026";"Lastschrift";"Bäckerei";"-3,20";"";
"""


def test_a_bank_export_is_read_from_its_headings_on():
    table = csv_table(BANK)
    assert table.headings == ["Buchungstag", "Buchungstext", "Empfänger", "Betrag (EUR)", "Notiz"]
    assert [row[3] for row in table.rows] == ["-84,10", "1.250,00", "-3,20"]
    assert table.rows[0] == ["02.11.2026", "Lastschrift", "Stadtwerke; Köln", "-84,10", ""]
    assert table.above == [
        ["Kontonummer:", "DE12 3456 / Girokonto"],
        ["Von:", "01.11.2026"],
        ["Kontostand vom 30.11.2026:", "1.234,56 EUR"],
    ]
    assert table.short == 0


@pytest.mark.parametrize(
    ("text", "headings", "rows", "above"),
    [
        # Excel's own first line, and a comma in every amount.
        ("sep=;\r\nΕίδος;Τιμή\r\nΡύζι;1,50\r\n", ["Είδος", "Τιμή"], [["Ρύζι", "1,50"]], []),
        # Excel fills the lines above a table up to its width.
        (
            "Rapport 2026,,\nVille,Mois,Total\nLyon,mai,5\nNice,mai,7\n",
            ["Ville", "Mois", "Total"],
            [["Lyon", "mai", "5"], ["Nice", "mai", "7"]],
            [["Rapport 2026"]],
        ),
        # A numbered export without a heading for the numbers.
        (
            ",name,name\n0,a,b\n1,c,d\n",
            ["#1", "name", "name (2)"],
            [["0", "a", "b"], ["1", "c", "d"]],
            [],
        ),
        # The last column has no heading, or a total has nothing after it.
        ("Tag|Wert\n1|2|x\n3|4|y\n", ["Tag", "Wert", "#3"], [["1", "2", "x"], ["3", "4", "y"]], []),
        (
            "Ort,Land\nGraz,AT,neu\nBern,CH,alt\n",
            ["Ort", "Land", "#3"],
            [["Graz", "AT", "neu"], ["Bern", "CH", "alt"]],
            [],
        ),
        ("名前,金額\n田中,100\n合計\n", ["名前", "金額"], [["田中", "100"], ["合計", ""]], []),
        ("Name\nAnna, Berlin\nBob\n", ["Name"], [["Anna, Berlin"], ["Bob"]], []),
        ("a\tb\n1\t\n2\t\n", ["a", "b"], [["1", ""], ["2", ""]], []),
    ],
)
def test_tables_as_programs_export_them(text, headings, rows, above):
    table = csv_table(text)
    assert (table.headings, table.rows, table.above) == (headings, rows, above)


@pytest.mark.parametrize(
    ("text", "headings", "unnamed"),
    [
        ("02.01.2026;REWE;-12,30\n03.01.2026;Miete;-900,00\n", ["#1", "#2", "#3"], True),
        ("Ρύζι,1.50 €\nΓάλα,2.10 €\n", ["#1", "#2"], True),
        # A heading may be a year or a day, with amounts below it.
        ("Ort;2025;2026\nBonn;3;4\nKöln;5;6\n", ["Ort", "2025", "2026"], False),
        ("Ort;01.12.2026\nBonn;3,50\nKöln;5,10\n", ["Ort", "01.12.2026"], False),
    ],
)
def test_the_first_line_of_a_list_without_headings_is_a_row(text, headings, unnamed):
    table = csv_table(text)
    assert (table.headings, table.unnamed) == (headings, unnamed)
    assert len(table.rows) == 2


def test_a_row_that_does_not_fit_is_named_and_never_moved():
    with pytest.raises(OutputError, match=r"Row 2 .*4 cells.*Meier, +Hans, 5"):
        csv_table("Id,Name,Betrag\n1,Anna,3\n2,Meier, Hans,5\n3,Bob,4\n")


@pytest.mark.parametrize("text", ["", "\n\n", 'a,b\n1,"open\n'])
def test_what_is_no_table_is_refused(text):
    with pytest.raises(OutputError, match="unreadable"):
        csv_table(text)


def test_rows_that_end_early_are_counted():
    assert csv_table("a;b;c\n1;2;3\n4;5\n6;7;8\n").short == 1
