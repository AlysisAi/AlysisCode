"""Reading on in long files: finding words in a PDF, and the rows past a workbook's preview."""

import csv
import datetime
import io
import json
from pathlib import Path

import pytest
from openpyxl import Workbook
from PIL import Image
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from alysis_code.documents.__main__ import FONT_DIRECTORY
from alysis_code.office.operations import run_operation


def operate(root: Path, **arguments) -> dict:
    return run_operation(
        root,
        {"action": "inspect", **arguments},
        read_guard=lambda _path: None,
        write_guard=lambda _path: None,
    )


@pytest.fixture
def long_pdf(tmp_path):
    font = next(FONT_DIRECTORY.glob("LiberationSans-Regular.ttf"))
    pdfmetrics.registerFont(TTFont("FindFont", str(font)))
    canvas = Canvas(str(tmp_path / "έκθεση.pdf"))
    for number in range(1, 121):
        canvas.setFont("FindFont", 11)
        canvas.drawString(50, 700, f"Σελίδα {number}: συνηθισμένες δαπάνες")
        if number == 87:
            canvas.drawString(50, 660, "Ο κωδικός της αποθήκης Βόλου")
            canvas.drawString(50, 640, "είναι ΚΥΠΑΡΙΣΣΙ-4471, see also the Résumé.")
        canvas.showPage()
    canvas.drawImage(_picture(), 50, 50)
    canvas.showPage()
    canvas.save()
    return tmp_path


def _picture():
    from reportlab.lib.utils import ImageReader

    return ImageReader(Image.new("RGB", (60, 60), "black"))


@pytest.mark.parametrize(
    ("words", "matched"),
    [
        ("αποθήκης Βόλου", "as written"),
        ("ΑΠΟΘΉΚΗΣ  βόλου", "as written"),
        ("Βόλου είναι", "as written"),  # across a line break
        ("αποθηκης βολου", "without accents"),
        ("resume", "without accents"),
        ("Βόλου κωδικός", "all words, not together"),
    ],
)
def test_words_are_found_wherever_they_stand_in_a_long_pdf(long_pdf, words, matched):
    result = operate(long_pdf, source="έκθεση.pdf", find=words)

    assert result["found_on_pages"] == [87]
    assert result["matched"] == matched
    assert "ΚΥΠΑΡΙΣΣΙ" in result["passages"] or words == "resume"
    # A scan can't be searched; that is said, not taken for "not in the document".
    assert result["pages_without_text"] == 1 and "121" in result["guidance"]


@pytest.mark.parametrize(
    ("words", "written"),
    [("Lodz", "Łódź"), ("sorensen", "Sørensen"), ("ısparta", "ISPARTA"), ("Қазан", "Казан")],
)
def test_a_letter_is_found_by_the_plain_one_people_type_for_it(words, written):
    from alysis_code.documents.finding import look_for

    texts = ["…", f"12. {written}, 2026"]
    assert look_for(texts, words) == ("without accents", [(1, 4)])
    assert look_for([*texts, words], words) == ("as written", [(2, 0)])


def test_a_search_counts_every_spelling_and_words_split_at_a_line_end(tmp_path):
    from reportlab.pdfgen.canvas import Canvas

    canvas = Canvas(str(tmp_path / "a.pdf"))
    for lines in (
        ["Le résumé est ici"],
        ["Voir le resume"],
        ["un long resu-", "me coupe"],
        ["rien"],
        ["the self-", "service desk"],
        ["la publi-", "cité"],
    ):
        for number, line in enumerate(lines):
            canvas.drawString(50, 700 - 14 * number, line)
        canvas.showPage()
    canvas.save()

    def found(words):
        return operate(tmp_path, source="a.pdf", find=words)

    accented = found("résumé")
    assert (accented["found_on_pages"], accented["matched"]) == ([1], "as written")
    assert accented["also_found"] == [{"matched": "without accents", "found_on_pages": [2, 3]}]
    assert "also_found" in accented["guidance"]
    assert found("resume coupe")["found_on_pages"] == [3]
    for words in ("self-service", "selfservice"):
        assert found(words)["found_on_pages"] == [5]
    assert found("publicité")["found_on_pages"] == [6]
    assert "also_found" not in found("rien")


def test_a_search_says_when_nothing_is_found_and_keeps_to_its_pages(long_pdf):
    nothing = operate(long_pdf, source="έκθεση.pdf", find="倉庫")
    elsewhere = operate(long_pdf, source="έκθεση.pdf", find="Βόλου", pages="1-50")
    common = operate(long_pdf, source="έκθεση.pdf", find="Σελίδα")

    assert nothing["found_on_pages"] == [] and nothing["matched"] == "nothing"
    assert "in other words" in nothing["guidance"] and "in other words" not in common["guidance"]
    assert elsewhere["found_on_pages"] == [] and elsewhere["pages_searched"] == "1-50"
    assert len(common["found_on_pages"]) == 40 and common["more_pages_with_matches"] == 80


def workbook(root: Path, rows: int, columns: int = 3) -> float:
    book = Workbook()
    sheet = book.active
    sheet.title = "Umsätze 2026"
    sheet.append(["Datum", "Kunde", "Betrag", *(f"Extra {i}" for i in range(columns - 3))])
    total = 0
    for number in range(rows):
        total += number
        sheet.append(
            [
                datetime.date(2026, 1 + number % 12, 1),
                f"Kunde {number % 7}",
                number,
                *(number for _ in range(columns - 3)),
            ]
        )
    book.create_sheet("Notizen")["B2"] = "nur eine Zelle"
    book.save(root / "Umsätze.xlsx")
    return total


@pytest.mark.parametrize(("rows", "columns"), [(900, 3), (12_000, 8)])
def test_every_row_of_a_long_workbook_can_be_read(tmp_path, rows, columns):
    total = workbook(tmp_path, rows, columns)
    content = operate(tmp_path, source="Umsätze.xlsx")["content"]
    following = content["sheets"][0].get("next_cells") or content["first_cells"]["next_cells"]
    assert following

    amounts, cells = [], "Umsätze 2026!A2:C1048576"
    while cells:
        part = operate(tmp_path, source="Umsätze.xlsx", cells=cells)
        assert len(json.dumps(part, ensure_ascii=False)) < 40_000
        amounts += [row["C"] for row in part["rows"]]
        cells = part.get("next_cells")
    assert len(amounts) == rows and sum(amounts) == total
    assert operate(tmp_path, source="Umsätze.xlsx", cells=following)["rows"]


def test_a_range_is_saved_as_csv_for_calculating(tmp_path):
    total = workbook(tmp_path, 900)

    result = operate(tmp_path, source="Umsätze.xlsx", cells="'Umsätze 2026'!A:C", output="w/a.csv")

    with (tmp_path / "w/a.csv").open(encoding="utf-8", newline="") as stream:
        saved = list(csv.reader(stream))
    assert result["csv_rows"] == len(saved) == 901
    assert saved[1] == ["2026-01-01", "Kunde 0", "0"]
    assert sum(int(row[2]) for row in saved[1:]) == total


def test_numbers_shown_with_leading_zeros_keep_them(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "Kunden"
    shown = [
        (1067, "00000", "01067"),
        (1067, "[$-407]00000", "01067"),
        (10671234, r"00000\-0000;-0", "01067-1234"),
        (7, '"Nr. "000', "Nr. 007"),
        (0, "000", "000"),
        # These have no zeros in front, and are no codes made of digits alone.
        (81067, "00000", None),
        (1067, "General", None),
        (1067, "#,##0", None),
        (5, "0.00", None),
        (5, "00%", None),
        (-7, "000", None),
    ]
    sheet.append(["PLZ"])
    for value, number_format, _text in shown:
        sheet.append([value])
        sheet.cell(sheet.max_row, 1).number_format = number_format
    book.save(tmp_path / "Kunden.xlsx")
    read = operate(tmp_path, source="Kunden.xlsx", cells="Kunden!A2:A20")
    assert [row["A"] for row in read["rows"]] == [
        value if text is None else {"value": value, "shown": text} for value, _, text in shown
    ]
    operate(tmp_path, source="Kunden.xlsx", cells="Kunden", output="Kunden.csv")
    with (tmp_path / "Kunden.csv").open(encoding="utf-8", newline="") as saved:
        rows = [row[0] for row in csv.reader(saved)][1:]
    # Beside words, the file has the number alone, to calculate with.
    assert rows == [
        str(value) if text is None else text.removeprefix("Nr. ") for value, _, text in shown
    ]


def test_a_column_of_codes_or_amounts_is_saved_in_one_way(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "Kunden"
    # A code looks the same with and without a zero in front, and an amount stays a number.
    columns = {
        "000-00-0000": {12345678: "012-34-5678", 123456789: "123-45-6789"},
        r"00000\-0000": {
            10671234: "01067-1234",
            810671234: "81067-1234",
            1810671234: "181067-1234",
        },
        '00" kg"': {7: "07", 12: "12"},
        '00000;-00000;"-"': {0: "0", 1067: "01067"},
        "000/0": {7: "7"},
    }
    for column, (number_format, shown) in enumerate(columns.items(), 1):
        for row, value in enumerate(shown, 1):
            sheet.cell(row, column, value).number_format = number_format
    book.save(tmp_path / "Kunden.xlsx")
    operate(tmp_path, source="Kunden.xlsx", cells="Kunden", output="Kunden.csv")
    with (tmp_path / "Kunden.csv").open(encoding="utf-8", newline="") as saved:
        rows = list(csv.reader(saved))
    for column, shown in enumerate(columns.values()):
        assert [row[column] for row in rows[: len(shown)]] == list(shown.values())
    read = operate(tmp_path, source="Kunden.xlsx", cells="Kunden!A1:C2")
    assert [row["A"]["shown"] for row in read["rows"]] == ["012-34-5678", "123-45-6789"]
    assert [row["C"] for row in read["rows"]] == [{"value": 7, "shown": "07 kg"}, 12]


def test_formulas_show_their_text_and_saved_result(tmp_path):
    import xlsxwriter

    data = io.BytesIO()
    with xlsxwriter.Workbook(data) as book:
        sheet = book.add_worksheet("合計")
        sheet.write_row(0, 0, [2, 3])
        sheet.write_formula(0, 2, "=A1+B1", None, 5)
    (tmp_path / "a.xlsx").write_bytes(data.getvalue())

    result = operate(tmp_path, source="a.xlsx", cells="合計")

    assert result["rows"] == [
        {"row": 1, "A": 2, "B": 3, "C": {"formula": "=A1+B1", "saved_result": 5}}
    ]


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({"cells": "Blatt!A1:B2"}, "Umsätze 2026, Notizen"),
        ({"cells": "A1:B2"}, "name one of the workbook's sheets"),
        ({"cells": "Notizen!B9:A1"}, "increasing"),
        ({"cells": "Notizen!hello"}, "must end in a range"),
        ({"output": "a.csv"}, "only with cells"),
        ({"cells": "Notizen", "output": "a.xlsx"}, ".csv"),
        ({"cells": "Notizen!A1:B2;Blatt!A1"}, "Umsätze 2026, Notizen"),
        ({"cells": "Notizen!A1;A2", "output": "a.csv"}, "one area"),
        ({"find": "x", "cells": "Notizen", "output": "a.csv"}, "find or output"),
    ],
)
def test_a_wrong_request_says_what_to_change(tmp_path, arguments, said):
    workbook(tmp_path, 3)

    with pytest.raises(ValueError, match="(?s).*") as caught:
        operate(tmp_path, source="Umsätze.xlsx", **arguments)

    assert said in str(caught.value)
    assert not list(tmp_path.glob("*.csv"))


def test_a_new_workbook_totals_the_rows_of_an_existing_one(tmp_path):
    from openpyxl import load_workbook

    total = workbook(tmp_path, 900)
    spec = {
        "sheets": [
            {
                "name": "Summen",
                "rows": [
                    ["Januar", {"formula": "=SUMIFS(Daten!C2:C901,Daten!A2:A901,DATE(2026,1,1))"}],
                    ["Gesamt", {"formula": "=SUM(Daten!C2:C901)"}],
                ],
            },
            {
                "name": "Daten",
                "rows_from": {"source": "Umsätze.xlsx", "cells": "Umsätze 2026"},
                "header_row": True,
            },
        ]
    }
    (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
    read = []

    run_operation(
        tmp_path,
        {"action": "create", "format": "xlsx", "spec": "spec.json", "output": "Neu.xlsx"},
        read_guard=read.append,
        write_guard=lambda _path: None,
    )

    book = load_workbook(tmp_path / "Neu.xlsx")
    assert "Umsätze.xlsx" in read  # the same permission as opening that file
    assert book["Daten"]["A2"].value == datetime.datetime(2026, 1, 1)
    assert sum(row[0] for row in book["Daten"].iter_rows(2, 901, 3, 3, values_only=True)) == total


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"rows": [["x"]]}, "not both"),
        ({"rows_from": "Umsätze.xlsx"}, "needs source"),
        ({"rows_from": {"source": "../a.xlsx", "cells": "A1"}}, "(?s)."),
        ({"rows_from": {"source": "Umsätze.xlsx", "cells": "Notizen!D4:E9"}}, "no filled cells"),
    ],
)
def test_rows_that_cannot_be_brought_in_are_explained(tmp_path, change, said):
    workbook(tmp_path, 3)
    sheet = {"name": "D", "rows_from": {"source": "Umsätze.xlsx", "cells": "Notizen"}, **change}
    (tmp_path / "spec.json").write_text(json.dumps({"sheets": [sheet]}), encoding="utf-8")

    with pytest.raises((ValueError, OSError), match=said):
        run_operation(
            tmp_path,
            {"action": "create", "format": "xlsx", "spec": "spec.json", "output": "Neu.xlsx"},
            read_guard=lambda _path: None,
            write_guard=lambda _path: None,
        )
    assert not (tmp_path / "Neu.xlsx").exists()
