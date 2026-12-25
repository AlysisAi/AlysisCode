"""Hebrew, Arabic and other right-to-left text in a PDF is read in its own order."""

import io
import time
from pathlib import Path

import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

import alysis_code.documents as document_tools
from alysis_code.documents.right_to_left import reading_order
from tests.test_bots_documents import read
from tests.test_document_operations import tools_for

# As it is read, and as it is drawn from left to right.
RIGHT_TO_LEFT = [
    ("שלום עולם 2025 חשבון 1,234.50", "1,234.50 ןובשח 2025 םלוע םולש"),
    (
        "התקנת Windows 11 Pro במחשב (גרסה חדשה) בתאריך 12/05/2025.",
        ".12/05/2025 ךיראתב (השדח הסרג) בשחמב Windows 11 Pro תנקתה",
    ),
    ("ההנחה היא 15% על €250.00", "€250.00 לע 15% איה החנהה"),
    ("ראו https://example.org/a?b=1 לפרטים", "םיטרפל https://example.org/a?b=1 ואר"),
    ("הטלפון הוא 210-555-1234 (שלוחה 7).", ".(7 החולש) 210-555-1234 אוה ןופלטה"),
]
LEFT_TO_RIGHT = [
    ("The word שלום עולם means hello world.", "The word םלוע םולש means hello world."),
    ("Name: דוד כהן", "Name: ןהכ דוד"),
    ("Total 12% of 40 (net)", "Total 12% of 40 (net)"),
]


def drawn_page(rotation: int) -> bytes:
    fonts = Path(document_tools.__file__).parent / "fonts"
    font = TTFont("Hebrew", str(fonts / "LiberationSans-Regular.ttf"))
    # The bundled font has no Hebrew shapes. What the letters look like doesn't matter here: a
    # PDF's text comes from the codes beside them.
    for letter in range(0x05D0, 0x05EB):
        font.face.charToGlyph[letter] = font.face.charToGlyph[ord("n")]
        font.face.charWidths[letter] = font.face.charWidths[ord("n")]
    font.face.name = b"TestHebrew"  # ReportLab shares one font among those of one face name
    pdfmetrics.registerFont(font)
    out = io.BytesIO()
    canvas = Canvas(out, pagesize=(600, 600))
    canvas.setPageRotation(rotation)
    canvas.rotate(rotation)
    canvas.translate(-600 if rotation in (180, 270) else 0, -600 if rotation in (90, 180) else 0)
    canvas.setFont("Hebrew", 12)
    height = 550
    for _, line in RIGHT_TO_LEFT:
        canvas.drawRightString(550, height, line)
        height -= 30
    for _, line in LEFT_TO_RIGHT:
        canvas.drawString(50, height, line)
        height -= 30
    canvas.save()
    return out.getvalue()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_lines_are_read_in_the_order_they_are_written(tmp_path, rotation):
    data = drawn_page(rotation)
    expected = "\n".join(line for line, _ in RIGHT_TO_LEFT + LEFT_TO_RIGHT)
    assert expected in read("page.pdf", data)["content"]
    (tmp_path / "page.pdf").write_bytes(data)
    tool = tools_for(tmp_path)["document_operation"]
    result = tool.run({"action": "inspect", "source": "page.pdf"})
    assert expected in result["pages"][0]["content"]


@pytest.mark.parametrize(
    ("written", "drawn"),
    [
        ("مرحبا بالعالم، الفاتورة رقم 57", "57 مقر ةروتافلا ،ملاعلاب ابحرم"),
        ("الرقم ١٢٣٤٫٥٠ من شركة Alysis AI", "Alysis AI ةكرش نم ١٢٣٤٫٥٠ مقرلا"),
        # After an Arabic letter a range is drawn from the right, and a sign on the other side of
        # its number; after a Hebrew one both stand as in English.
        ("كانت 2020-2024 بين", "نيب 2024-2020 تناك"),
        ("هاتف 210-555-1234", "1234-555-210 فتاه"),
        ("خصم 50% على €250.00", "250.00€ ىلع %50 مصخ"),
        ("تاريخ 24/12/2026 الساعة 12:30", "12:30 ةعاسلا 24/12/2026 خيرات"),
        ("بين ٢٠٢٠-٢٠٢٤ فقط", "طقف ٢٠٢٤-٢٠٢٠ نيب"),
        ("نسخة Windows 11-24 هنا", "انه Windows 11-24 ةخسن"),
        ("היה 2020-2024 ואז 50%", "50% זאו 2020-2024 היה"),
        ("[מצורף] ראו (א) וגם (ב)", "(ב) םגו (א) ואר [ףרוצמ]"),
    ],
)
def test_the_drawn_order_is_turned_into_the_reading_order(written, drawn):
    assert reading_order(list(drawn), True) == written


def test_a_very_long_line_of_numbers_takes_no_longer_for_each_of_them():
    started = time.monotonic()
    assert reading_order([*("1 " * 40_000), "ع"]).startswith("ع")
    assert time.monotonic() - started < 5
