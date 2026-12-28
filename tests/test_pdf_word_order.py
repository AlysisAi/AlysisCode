"""Words that a PDF draws out of turn are read where they stand on the page."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

import alysis_code.documents as document_tools
from tests.test_bots_documents import read

LINES = [
    "Σύνολο 1.250,50 € (με ΦΠΑ 24%) για το προϊόν X-200.",
    "Встреча 10 мая 2026 года в 9:30, кабинет № 5, договор АБ-17.",
    "Toplantı 10 Mayıs 2026 günü saat 9:30'da, 5. kat.",
    "The meeting is on 10 May 2026 at 9:30, room 5.",
]


def page(draw, rotation: int = 0) -> str:
    fonts = Path(document_tools.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont("Order", str(fonts / "LiberationSans-Regular.ttf")))
    out = io.BytesIO()
    canvas = Canvas(out, pagesize=(600, 600))
    canvas.setPageRotation(rotation)
    canvas.rotate(rotation)
    canvas.translate(-600 if rotation in (180, 270) else 0, -600 if rotation in (90, 180) else 0)
    canvas.setFont("Order", 12)
    draw(canvas)
    canvas.save()
    return read("page.pdf", out.getvalue())["content"]


def draw_letters_last(canvas, line: str, height: float) -> None:
    """As LibreOffice draws a line whose font has the digits and signs and lacks the letters.

    All the font has goes into one string with gaps in it, and the letters into another."""
    font = pdfmetrics.getFont("Order")
    for letters in (False, True):
        text = canvas.beginText(50, height)
        text.setFont("Order", 12)
        shown, gap = "", 0.0
        for char in line:
            if char.isalpha() == letters:
                [(subset, code)] = font.splitString(char, canvas._doc)
                assert subset == 0  # all in one part of the font, so in one string
                shown += f"{-gap:.0f} <{code.hex()}> "
                gap = 0.0
            else:
                gap += font.stringWidth(char, 1000)
        text._code.append(f"{font.getSubsetInternalName(0, canvas._doc)} 12 Tf [{shown}] TJ")
        canvas.drawText(text)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_words_are_read_where_they_stand(rotation: int) -> None:
    def draw(canvas) -> None:
        for at, line in enumerate(LINES):
            draw_letters_last(canvas, line, 550 - 30 * at)

    assert "\n".join(LINES) in page(draw, rotation)


def test_text_drawn_upside_down_keeps_its_order() -> None:
    def draw(canvas) -> None:
        canvas.translate(400, 300)
        canvas.rotate(180)
        canvas.drawString(0, 0, "Ανάποδα 180")

    assert "Ανάποδα 180" in page(draw)


def test_letters_drawn_on_top_of_each_other_stay_as_they_are() -> None:
    def draw(canvas) -> None:
        canvas.drawString(50, 500, "Προσχέδιο")
        canvas.drawString(60, 502, "Τελικό")

    text = page(draw)
    assert "Προσχέδιο" in text and "Τελικό" in text
