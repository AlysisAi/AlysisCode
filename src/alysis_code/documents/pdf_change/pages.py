"""Open a PDF to change it, and see whether its pages still look as before."""

from __future__ import annotations

import io
import logging
import time
from collections.abc import Iterable
from contextlib import closing
from typing import NamedTuple

import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter

from .names import keep_bytes

keep_bytes()

# Comparing a very long document stops here; its remaining pages are taken as they are.
_COMPARE_SECONDS = 30
# How dark a difference must be to count, and how many such points are chance.
_DARK, _SPECKS = 96, 3


class Box(NamedTuple):
    """In the page's own coordinates, from the bottom left."""

    left: float
    bottom: float
    right: float
    top: float

    def holds(self, x: float, y: float) -> bool:
        return self.left <= x <= self.right and self.bottom <= y <= self.top

    def meets(self, other: Box) -> bool:
        return min(self.right, other.right) > max(self.left, other.left) and min(
            self.top, other.top
        ) > max(self.bottom, other.bottom)


def saved(writer: PdfWriter) -> bytes:
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


def rewritten(data: bytes, password: str | None = None) -> bytes:
    """The same document written anew by PDFium, which repairs much and drops a password."""
    stream = io.BytesIO()
    with closing(pdfium.PdfDocument(data, password=password)) as pdf:
        pdf.save(stream, flags=pdfium.raw.FPDF_REMOVE_SECURITY)
    return stream.getvalue()


def open_to_change(data: bytes) -> PdfWriter:
    """``data`` has no password. Some files are read in full only once they are written anew."""
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    for attempt in (lambda: data, lambda: rewritten(data)):
        try:
            writer = PdfWriter(clone_from=PdfReader(io.BytesIO(attempt())))
            if not changed_pages(data, saved(writer)):
                return writer
        except Exception:  # noqa: BLE001 - a damaged file fails in any way
            continue
    raise ValueError(
        "This PDF is damaged or built so unusually that a change could lose something in it, so "
        "nothing was written."
    )


def changed_pages(before: bytes, after: bytes, order: list[int] | None = None) -> list[int]:
    """The pages that look different, apart from their notes and form fields. ``order`` says which
    page of the old version stands at each place of the new one."""
    until = time.monotonic() + _COMPARE_SECONDS
    with closing(pdfium.PdfDocument(before)) as old, closing(pdfium.PdfDocument(after)) as new:
        order = order or list(range(1, len(old) + 1))
        if len(order) != len(new):
            return order
        return [
            number
            for place, number in enumerate(order)
            if time.monotonic() < until and looks_different(old[number - 1], new[place])
        ]


def looks_different(before, after, boxes: Iterable[Box] = ()) -> bool:
    """Whether two versions of a page differ outside the boxes, small and in gray."""
    from PIL import ImageChops, ImageDraw

    images = []
    for page in (before, after):
        page.set_rotation(0)
        left, _, right, top = page.get_bbox()
        width, height = page.get_size()
        if min(width, height) < 1:
            return after.get_size() != before.get_size()
        scale = min(1.0, 1500 / max(width, height))
        images.append(page.render(scale=scale, draw_annots=False).to_pil().convert("L"))
    if images[0].size != images[1].size:
        return True
    difference = ImageChops.difference(*images)
    pen = ImageDraw.Draw(difference)
    for box in boxes:
        # A letter may reach a little out of its own place.
        spare = (box.top - box.bottom) / 4 + 1
        pen.rectangle(
            (
                (box.left - left - spare) * scale,
                (top - box.top - spare) * scale,
                (box.right - left + spare) * scale,
                (top - box.bottom + spare) * scale,
            ),
            fill=0,
        )
    return sum(difference.histogram()[_DARK:]) > _SPECKS
