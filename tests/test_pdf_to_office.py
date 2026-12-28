"""A person's PDF as a Word or Excel file: every row and word comes along, or the result says so."""

from __future__ import annotations

import datetime
import io
from pathlib import Path

import pytest

pytest.importorskip("reportlab")
pytest.importorskip("openpyxl")
pytest.importorskip("docx")

from docx import Document
from openpyxl import load_workbook
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import FloatObject, NameObject, NumberObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from alysis_code import documents
from alysis_code.documents import pdf_layout
from alysis_code.documents.pdf_layout import _before_next_line
from alysis_code.office import from_pdf
from alysis_code.office.from_pdf import _notes, converted
from alysis_code.office.operations import run_operation
from alysis_code.office.typed_cells import Findings, decimal_sign, typed

FONT = "TestSans"
pdfmetrics.registerFont(
    TTFont(FONT, next((Path(documents.__file__).parent / "fonts").rglob("*Sans*Regular*.ttf")))
)


def convert(root: Path, output: str, **options) -> dict:
    return run_operation(
        root,
        {
            "action": "create",
            "format": Path(output).suffix[1:],
            "source": "in.pdf",
            "output": output,
            **options,
        },
        read_guard=lambda path: None,
        write_guard=lambda path: None,
    )


def draw(root: Path, *pages, size=(595, 842)) -> None:
    canvas = Canvas(str(root / "in.pdf"), pagesize=size)
    for page in pages:
        canvas.setFont(FONT, 10)
        page(canvas)
        canvas.showPage()
    canvas.save()


def put(canvas: Canvas, y: float, *cells: tuple[float, str], right: bool = False) -> None:
    for x, text in cells:
        (canvas.drawRightString if right else canvas.drawString)(x, 842 - y, text)


def values(root: Path, name: str = "out.xlsx") -> list[tuple]:
    return list(load_workbook(root / name).worksheets[0].iter_rows(values_only=True))


ENTRIES = [
    ("01.03.2026", "Ενοίκιο αίθουσας", "1.250,00", "", "8.750,00"),
    ("03.03.2026", "Mitgliedsbeitrag Öz", "", "300,00", "9.050,00"),
    ("14.03.2026", "Porto", "12,35", "", "9.037,65"),
    ("15.03.2026", "Druckerei", "89,99", "", "8.947,66"),
    ("28.03.2026", "Spende", "", "1.000,00", "9.947,66"),
]


def statement(entries):
    def page(canvas):
        put(canvas, 40, (60, "Kontoauszug März"))
        put(canvas, 80, (60, "Datum"), (140, "Text"))
        put(canvas, 80, (360, "Soll"), (440, "Haben"), (530, "Saldo"), right=True)
        for row, (day, text, out, into, balance) in enumerate(entries):
            y = 100 + 16 * row
            put(canvas, y, (60, day), (140, text))
            put(canvas, y, (360, out), (440, into), (530, balance), right=True)

    return page


def test_a_statement_over_two_pages_is_one_sheet_with_each_amount_in_its_column(tmp_path):
    draw(tmp_path, statement(ENTRIES[:3]), statement(ENTRIES[3:]))
    result = convert(tmp_path, "out.xlsx")
    rows = values(tmp_path)
    assert rows[0] == ("Datum", "Text", "Soll", "Haben", "Saldo")
    assert [row[1] for row in rows[1:]] == [entry[1] for entry in ENTRIES]
    assert [row[2] for row in rows[1:]] == [1250, None, 12.35, 89.99, None]
    assert [row[3] for row in rows[1:]] == [None, 300, None, None, 1000]
    assert rows[3][0] == datetime.datetime(2026, 3, 14)
    cell = load_workbook(tmp_path / "out.xlsx").worksheets[0]["C2"]
    assert cell.number_format == "#,##0.00"
    assert result["sheets"][0]["from_pages"] == "1, 2"
    assert "Kontoauszug" in result["not_in_the_workbook"]
    assert "tell_the_person" not in result


def test_a_table_with_lines_keeps_joined_cells_and_wrapped_words(tmp_path):
    def page(canvas):
        for y in (100, 130, 160, 190):
            canvas.line(60, 842 - y, 420, 842 - y)
        canvas.line(60, 842 - 220, 420, 842 - 220)
        for x in (60, 180, 420):
            canvas.line(x, 842 - 100, x, 842 - 220)
        canvas.line(300, 842 - 130, 300, 842 - 220)  # The heading reaches over two columns.
        put(canvas, 118, (64, "Χώρος"), (184, "Ώρες"))
        put(canvas, 142, (64, "Großer Veranstal-"), (184, "Mo"), (304, "8"))
        put(canvas, 154, (64, "tungsraum"))
        put(canvas, 178, (64, "Küche"), (184, "Di"), (304, "10"))
        put(canvas, 208, (64, "Garten"), (304, "12"))

    draw(tmp_path, page)
    convert(tmp_path, "out.xlsx")
    assert values(tmp_path) == [
        ("Χώρος", "Ώρες", None),
        ("Großer Veranstaltungsraum", "Mo", 8),
        ("Küche", "Di", 10),
        ("Garten", None, 12),
    ]
    convert(tmp_path, "out.docx")
    table = Document(tmp_path / "out.docx").tables[0]
    assert table.cell(0, 1)._tc is table.cell(0, 2)._tc
    assert table.cell(1, 0).text == "Großer Veranstaltungsraum"


def test_two_amounts_in_one_place_never_become_one_number(tmp_path):
    def page(canvas):
        for row in range(4):
            y = 100 + 16 * row
            put(canvas, y, (60, f"Posten {row}"), (200, "1 224" if row == 2 else f"1 2{row}4"))
            put(canvas, y, (232, "853") if row == 2 else (400, "7"))

    draw(tmp_path, page)
    result = convert(tmp_path, "out.xlsx")
    assert 1224853 not in [value for row in values(tmp_path) for value in row]
    assert (
        "853" in str(values(tmp_path))
        and "stayed text" in str(result)
        or (853 in values(tmp_path)[2])
    )


@pytest.mark.parametrize(
    ("column", "expected"),
    [
        (["1.234,50", "2,00"], [1234.5, 2.0]),
        (["1,234.50", "2.00"], [1234.5, 2.0]),
        (["1 234,50 €", "-3,10 €"], [1234.5, -3.1]),
        (["11 789", "428,49", "3 100,00"], ["11 789", 428.49, 3100.0]),  # Goes on below?
        (["$1,250.00", "($3.10)"], [1250.0, -3.1]),
        (["(12.50)", "7.25-"], [-12.5, -7.25]),
        (["5,5 %", "12 %"], [0.055, 0.12]),
        (["1'250.00", "80.05"], [1250.0, 80.05]),
        (["12.345.678", "1.000"], [12345678, 1000]),
        (["1.234", "2.500"], ["1.234", "2.500"]),  # Thousands, or a little over one?
        (["00420", "10115"], ["00420", "10115"]),  # Postcodes.
        (["4000 1234 5678 9010", "4000 1234 5678 9011"], None),
        (["12345678901234567", "1"], ["12345678901234567", 1]),
        (["2026-03-14", "2026-04-01"], ["2026-03-14", "2026-04-01"]),
        (["14.3.2026", "1.4.2026"], ["2026-03-14", "2026-04-01"]),
        (["14/03/2026", "01/04/2026"], ["2026-03-14", "2026-04-01"]),
        (["03/14/2026", "04/01/2026"], ["2026-03-14", "2026-04-01"]),
        (["03/04/2026", "04/05/2026"], ["03/04/2026", "04/05/2026"]),  # March or April?
        (["31.02.2026", "1.3.2026"], ["31.02.2026", "2026-03-01"]),
        (["3-0", "1.2.3"], None),
    ],
)
def test_only_what_is_certain_becomes_a_number_or_a_date(column, expected):
    findings = Findings()
    rows = [[text] for text in column]
    found = typed(rows, 0, decimal_sign([rows]), findings)
    got = [cell["value"] if isinstance(cell, dict) else cell for (cell,) in found]
    assert got == (column if expected is None else expected)


def test_what_stays_text_for_want_of_a_sign_is_said(tmp_path):
    def page(canvas):
        for row, (amount, day) in enumerate(
            [("1.234", "03/04/2026"), ("2.500", "05/06/2026"), ("9.100", "07/08/2026")]
        ):
            put(canvas, 100 + 16 * row, (60, f"Item {row}"), (200, amount), (320, day))

    draw(tmp_path, page)
    said = " ".join(convert(tmp_path, "out.xlsx")["tell_the_person"])
    assert "thousands or decimals" in said and "'1.234'" in said
    assert "which the month" in said
    assert values(tmp_path)[0] == ("Item 0", "1.234", "03/04/2026")


PROSE = (
    "Der Raum wird sauber übergeben und in demselben Zustand zurückgegeben, und jede Änderung "
    "wird von beiden Seiten schriftlich bestätigt, bevor der Schlüssel den Besitzer wechselt. "
)


def wrapped(canvas: Canvas, text: str, x: float, y: float, width: float, step: float = 13) -> float:
    line = ""
    for word in text.split():
        if pdfmetrics.stringWidth(f"{line} {word}", FONT, 10) > width:
            canvas.drawString(x, 842 - y, line)
            line, y = "", y + step
        line = f"{line} {word}".strip()
    canvas.drawString(x, 842 - y, line)
    return y + step


def test_a_letter_becomes_headings_paragraphs_points_links_and_pictures(tmp_path):
    photo = io.BytesIO()
    Image.effect_noise((160, 120), 80).convert("RGB").save(photo, "PNG")

    def page(number):
        def paint(canvas):
            put(canvas, 30, (60, "Verein Öz, Μέλη"))
            put(canvas, 815, (290, f"Seite {number}"))
            canvas.setFont(FONT, 18)
            put(canvas, 80, (60, f"Teil {number} Überblick"))
            canvas.setFont(FONT, 10)
            y = wrapped(canvas, PROSE * 2, 60, 110, 470)
            y = wrapped(canvas, PROSE, 60, y + 10, 470)
            put(canvas, y + 10, (60, "• Schlüssel abholen"))
            put(canvas, y + 24, (60, "• Τραπέζια"))
            put(canvas, y + 50, (60, "Fragen: verein@example.org"))
            canvas.linkURL("mailto:verein@example.org", (98, 842 - y - 53, 200, 842 - y - 40))
            photo.seek(0)
            canvas.drawImage(ImageReader(photo), 60, 842 - y - 200, 160, 120)

        return paint

    draw(tmp_path, page(1), page(2))
    result = convert(tmp_path, "out.docx")
    document = Document(tmp_path / "out.docx")
    texts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    assert texts[:3] == ["Teil 1 Überblick", (PROSE * 2).strip(), PROSE.strip()]
    styles = {paragraph.text: paragraph.style.name for paragraph in document.paragraphs}
    assert styles["Teil 2 Überblick"] == "Heading 1"
    assert styles["Τραπέζια"] == "List Bullet"
    assert "mailto:verein@example.org" in [
        part.target_ref for part in document.part.rels.values() if part.is_external
    ]
    assert result["holds"]["pictures"] == 1 or len(document.inline_shapes) == 2
    assert not document.tables
    section = document.sections[0]
    assert section.header.paragraphs[0].text == "Verein Öz, Μέλη"
    assert "PAGE" in section.footer._element.xml
    assert not any("Seite 1" in text or "Verein" in text for text in texts)


def test_words_beside_a_page_number_stay(tmp_path):
    def page(number):
        def paint(canvas):
            put(canvas, 30, (60, f"Ενότητα {number}"))
            wrapped(canvas, PROSE, 60, 110, 470)
            put(canvas, 815, (60, f"Σελίδα {number} από 3"))
            put(canvas, 830, (60, f"{number} Mai 2026"))

        return paint

    draw(tmp_path, page(1), page(2), page(3))
    convert(tmp_path, "out.docx")
    section = Document(tmp_path / "out.docx").sections[0]
    # The 1 is what a field shows until Word counts.
    assert [part.text for part in section.header.paragraphs] == ["Ενότητα 1"]
    assert [part.text for part in section.footer.paragraphs] == ["Σελίδα 1 από 1", "1 Mai 2026"]
    assert section.footer._element.xml.count("NUMPAGES") == 1  # 2026 is no number of pages.


def test_bold_made_by_drawing_text_twice_is_read_once(tmp_path):
    def paint(canvas):
        for shift in (0, 0.4):
            put(canvas, 60 + shift, (60 + shift, "Σύνολο ellipse 11.223,55 €"))
            for n, row in enumerate(ENTRIES):
                cells = zip((60, 160, 330, 400, 470), row, strict=True)
                put(canvas, 110 + 18 * n + shift, *((x + shift, text) for x, text in cells))

    draw(tmp_path, paint)
    convert(tmp_path, "out.docx")
    document = Document(tmp_path / "out.docx")
    assert document.paragraphs[0].text == "Σύνολο ellipse 11.223,55 €"
    cells = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert cells == [list(row) for row in ENTRIES]


def test_a_ligature_of_the_same_letter_twice_keeps_both(tmp_path):
    draw(tmp_path, lambda canvas: put(canvas, 60, (60, "Tariw für Schiwe, w")))
    path = tmp_path / "in.pdf"
    writer = PdfWriter(clone_from=path)
    for font in writer.pages[0]["/Resources"]["/Font"].values():
        if names := font.get_object().get("/ToUnicode"):
            names = names.get_object()
            data = names.get_data().replace(b"<0077>", b"<00660066>")  # The sign says "ff".
            names.update({NameObject("/Length"): NumberObject(len(data))})
            names.pop("/Filter", None)
            names._data = data
    writer.write(path)
    convert(tmp_path, "out.docx")
    assert Document(tmp_path / "out.docx").paragraphs[0].text == "Tariff für Schiffe, ff"


def test_text_from_right_to_left_is_to_be_compared():
    from alysis_code.documents.pdf_layout import Page, Paragraph, Style

    pages = [
        Page(number, 595, 842, [Paragraph([(text, Style(10))], 60, 72, 60, 200)])
        for number, text in ((1, "Guten Tag"), (2, "Guten Tag, שלום"))
    ]
    assert ["right to left is on pages 2." in note for note in _notes(pages, "docx")] == [True]


def test_signs_stay_in_their_line_when_the_font_states_no_usable_height(tmp_path):
    draw(tmp_path, lambda canvas: put(canvas, 60, (60, "Zu zahlen: 1.250,00 €, bitte bis Mai.")))
    path = tmp_path / "in.pdf"
    writer = PdfWriter(clone_from=path)
    for item in writer._objects:
        if isinstance(item, dict) and "/Ascent" in item:
            # As some programs write them: in points, where thousandths of the size are meant.
            item[NameObject("/Ascent")] = FloatObject("9.464")
            item[NameObject("/Descent")] = FloatObject("-2.73")
    writer.write(path)
    convert(tmp_path, "out.docx")
    texts = [paragraph.text for paragraph in Document(tmp_path / "out.docx").paragraphs]
    assert texts == ["Zu zahlen: 1.250,00 €, bitte bis Mai."]


def test_what_was_typed_into_a_form_comes_along(tmp_path):
    def page(canvas):
        form = canvas.acroForm
        put(canvas, 100, (60, "Name:"))
        form.textfield(name="n", x=120, y=737, width=250, height=18, value="Jörg Weiß Öztürk")
        put(canvas, 130, (60, "Newsletter"))
        form.checkbox(name="a", x=160, y=708, size=14, checked=True)
        put(canvas, 160, (60, "Fotokurs"))
        form.checkbox(name="b", x=160, y=678, size=14, checked=False)
        canvas.textAnnotation("Bitte prüfen", (400, 700, 420, 720))

    draw(tmp_path, page)
    result = convert(tmp_path, "out.docx")
    document = Document(tmp_path / "out.docx")
    cells = [cell.text for table in document.tables for row in table.rows for cell in row.cells]
    text = " ".join([paragraph.text for paragraph in document.paragraphs] + cells)
    assert " ".join(text.split()) == "Name: Jörg Weiß Öztürk Newsletter ☒ Fotokurs ☐"
    assert "1 comments" in str(result) and "Bitte prüfen" in str(result["tell_the_person"])


def test_text_in_two_columns_is_read_one_after_the_other_and_is_no_table(tmp_path):
    left, right = (
        PROSE * 3,
        "Τα κλειδιά επιστρέφονται την επόμενη μέρα έως τις δώδεκα το μεσημέρι. " * 6,
    )

    def page(canvas):
        put(canvas, 60, (60, "Rundbrief"))
        wrapped(canvas, left, 60, 100, 220)
        wrapped(canvas, right, 310, 100, 220)

    draw(tmp_path, page)
    convert(tmp_path, "out.docx")
    document = Document(tmp_path / "out.docx")
    assert not document.tables
    text = " ".join(paragraph.text for paragraph in document.paragraphs)
    assert text.index("Rundbrief") < text.index(PROSE.strip()) < text.index("Τα κλειδιά")
    assert " ".join(text.split()).endswith(" ".join(right.split()))
    with pytest.raises(ValueError, match="no table was found"):
        convert(tmp_path, "out.xlsx")
    assert not (tmp_path / "out.xlsx").exists()


def test_lines_stretched_to_the_edge_are_no_table(tmp_path):
    def page(canvas):
        for row, line in enumerate(
            ["Jede Änderung wird von", "beiden Seiten schriftlich", "am Tag danach wieder"]
        ):
            words = line.split()
            free = 160 - sum(pdfmetrics.stringWidth(word, FONT, 10) for word in words)
            x = 60.0
            for word in words:
                canvas.drawString(x, 842 - 100 - 13 * row, word)
                x += pdfmetrics.stringWidth(word, FONT, 10) + free / (len(words) - 1)

    draw(tmp_path, page)
    convert(tmp_path, "out.docx")
    assert not Document(tmp_path / "out.docx").tables


def test_a_page_turned_on_its_side_reads_as_it_is_shown(tmp_path):
    def page(canvas):
        canvas.setPageRotation(90)
        canvas.rotate(90)
        canvas.setFont(FONT, 10)
        for row, (name, amount) in enumerate(
            [("Ποσό", "Wert"), ("Άλφα", "10,50"), ("Βήτα", "20,75")]
        ):
            canvas.drawString(60, -100 - 16 * row, name)
            canvas.drawString(300, -100 - 16 * row, amount)

    draw(tmp_path, page)
    convert(tmp_path, "out.xlsx")
    assert values(tmp_path) == [("Ποσό", "Wert"), ("Άλφα", 10.5), ("Βήτα", 20.75)]


def test_a_scan_goes_into_word_as_a_picture_and_is_named(tmp_path):
    draw(
        tmp_path,
        lambda canvas: canvas.drawInlineImage(Image.new("RGB", (300, 400), "gray"), 0, 0, 595, 842),
    )
    assert "can't be edited or searched" in convert(tmp_path, "out.docx")["tell_the_person"][0]
    assert len(Document(tmp_path / "out.docx").inline_shapes) == 1
    with pytest.raises(ValueError, match="scans: 1.*asset_view"):
        convert(tmp_path, "out.xlsx")


def test_letters_that_the_file_does_not_name_become_no_noise(tmp_path, monkeypatch):
    draw(tmp_path, lambda canvas: wrapped(canvas, PROSE, 60, 100, 400))
    read = pdf_layout._words

    def nameless(page, fonts):
        words, aside = read(page, fonts)
        for word in words:
            word.text = "".join(chr(ord(char) % 32) for char in word.text)
        return words, aside

    monkeypatch.setattr(pdf_layout, "_words", nameless)
    data = (tmp_path / "in.pdf").read_bytes()
    result = converted(data, "docx", None, tmp_path / "out.docx")
    assert "can be read" in result["tell_the_person"][0]
    document = Document(tmp_path / "out.docx")
    assert not "".join(paragraph.text for paragraph in document.paragraphs).strip()
    assert len(document.inline_shapes) == 1


def test_a_page_that_never_stops_drawing_is_given_up(tmp_path, monkeypatch):
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        "/Resources << /Pattern << /P1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /PatternType 1 /PaintType 1 /TilingType 1 /BBox [0 0 10 10] /XStep 0.001 "
        "/YStep 0.001 /Resources << >> /Length 19 >>\nstream\nq 0 0 10 10 re f Q\nendstream",
        "<< /Length 41 >>\nstream\nq /Pattern cs /P1 scn 0 0 200 200 re f Q\nendstream",
    ]
    text = "".join(f"{n} 0 obj\n{body}\nendobj\n" for n, body in enumerate(objects, 1))
    (tmp_path / "in.pdf").write_text(f"%PDF-1.7\n{text}trailer << /Size 6 /Root 1 0 R >>\n%%EOF")
    monkeypatch.setattr(from_pdf, "_MOST_SECONDS", 4)
    with pytest.raises(ValueError, match="longer than 4 seconds"):
        convert(tmp_path, "out.docx")
    assert [path.name for path in tmp_path.iterdir()] == ["in.pdf"]


def test_pages_choose_and_wrong_calls_say_what_goes(tmp_path):
    draw(tmp_path, statement(ENTRIES[:3]), statement(ENTRIES[3:]))
    convert(tmp_path, "out.xlsx", pages="2")
    assert len(values(tmp_path)) == 3
    with pytest.raises(ValueError, match="has 2 pages"):
        convert(tmp_path, "a.xlsx", pages="3")
    with pytest.raises(ValueError, match="not both"):
        convert(tmp_path, "a.xlsx", spec="{}")
    with pytest.raises(ValueError, match="DOCX or an XLSX"):
        convert(tmp_path, "a.pptx")
    with pytest.raises(ValueError, match="extension"):
        convert(tmp_path, "a.doc", format="docx")
    with pytest.raises(ValueError, match="file with this name"):
        convert(tmp_path, "out.xlsx")


@pytest.mark.parametrize(
    ("line", "following", "joined"),
    [
        ("Veranstal-", "tungsraum", "Veranstaltungsraum"),
        ("Санкт\u00ad", "Петербург", "Санкт-Петербург"),
        ("επιστρο\u00ad", "φή", "επιστροφή"),
        ("2020-", "2024", "2020-2024"),
        ("the end -", "or not", "the end - or not"),
        ("two", "words", "two words"),
    ],
)
def test_a_word_parted_at_the_end_of_a_line_is_whole_again(line, following, joined):
    assert _before_next_line(line, following) + following == joined


@pytest.mark.parametrize("format_name", ["docx", "xlsx"])
def test_the_guide_for_a_format_names_the_way_from_a_pdf(tmp_path, format_name):
    Canvas(str(tmp_path / "Λογαριασμός.pdf")).save()

    def described(**also):
        return run_operation(
            tmp_path,
            {"action": "describe", "format": format_name, **also},
            read_guard=lambda path: None,
            write_guard=lambda path: None,
        )

    for guide in (described(), described(source="Λογαριασμός.pdf")):
        call = guide["to_turn_a_pdf_into_one"]
        assert (call["action"], call["format"]) == ("create", format_name)
    assert "to_turn_a_pdf_into_one" not in run_operation(
        tmp_path,
        {"action": "describe", "format": "pptx"},
        read_guard=lambda path: None,
        write_guard=lambda path: None,
    )


@pytest.mark.parametrize("action", ["read", "inspect"])
def test_reading_rows_of_figures_names_the_call_that_puts_them_into_excel(tmp_path, action):
    def run(**arguments):
        return run_operation(
            tmp_path,
            arguments,
            read_guard=lambda path: None,
            write_guard=lambda path: None,
            room=30_000,
        )

    days = [(f"{day:02}.03.2026", "Ενοίκιο", "45,90", "", "1.154,10") for day in range(1, 9)]
    draw(tmp_path, statement(days))
    (tmp_path / "in.pdf").rename(tmp_path / "Κινήσεις.pdf")
    found = run(action=action, source="Κινήσεις.pdf")
    assert list(found).index("to_put_these_rows_into_excel") < list(found).index("pages")
    assert run(**found["to_put_these_rows_into_excel"]["call"])["status"] == "created"
    assert (tmp_path / "Κινήσεις.xlsx").is_file()

    letter = Canvas(str(tmp_path / "letter.pdf"))
    for line in range(20):
        letter.drawString(72, 800 - 20 * line, f"We met on 3 March and talked about point {line}.")
    letter.save()
    assert "to_put_these_rows_into_excel" not in run(action=action, source="letter.pdf")
