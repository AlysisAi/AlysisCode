"""Put text, a stamp, a picture or page numbers onto pages that stay as they are."""

from __future__ import annotations

import io
import math
import unicodedata
from contextlib import closing
from itertools import count

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DictionaryObject,
    FloatObject,
    NameObject,
    StreamObject,
)

from .glyphs import _get, multiply, packed
from .pages import Box, saved
from .text import page_characters
from .words import Words

_MARGIN = 28  # Points between a page's edge and what is placed at its border.
_BOX_SIGNS = "\u2610\u25a1\u25a2\u2b1c\u25fb\u25ad"
_PLACES = {
    f"{row} {column}".strip(): (row, column)
    for row in ("top", "", "bottom")
    for column in ("left", "center", "right")
}


class View:
    """A page as it is seen: turned, and only its visible part. Points from the bottom left."""

    def __init__(self, page) -> None:
        box = page.cropbox
        self.left, self.bottom = float(box.left), float(box.bottom)
        width, height = float(box.width), float(box.height)
        self.turned = page.rotation % 360
        self.width, self.height = (height, width) if self.turned in (90, 270) else (width, height)
        # From what is seen to the page's own places.
        self.matrix = {
            0: (1, 0, 0, 1, self.left, self.bottom),
            90: (0, 1, -1, 0, self.left + width, self.bottom),
            180: (-1, 0, 0, -1, self.left + width, self.bottom + height),
            270: (0, -1, 1, 0, self.left, self.bottom + height),
        }[self.turned]

    def own(self, seen: Box) -> Box:
        a, b, c, d, e, f = self.matrix
        xs = [a * x + c * y + e for x in (seen.left, seen.right) for y in (seen.bottom, seen.top)]
        ys = [b * x + d * y + f for x in (seen.left, seen.right) for y in (seen.bottom, seen.top)]
        return Box(min(xs), min(ys), max(xs), max(ys))

    def seen(self, own: Box) -> Box:
        a, b, c, d, e, f = self.matrix
        # The matrix only turns and moves, so its transpose turns back.
        xs = [a * (x - e) + b * (y - f) for x in (own.left, own.right) for y in (own.bottom, own.top)]  # fmt: skip
        ys = [c * (x - e) + d * (y - f) for x in (own.left, own.right) for y in (own.bottom, own.top)]  # fmt: skip
        return Box(min(xs), min(ys), max(xs), max(ys))


def line_runs(text: str, bold: bool = False) -> list[tuple[str, str]]:
    """The fonts that draw a line of text, each with its part of it."""
    from alysis_code.documents import __main__ as fonts

    if any(low <= ord(c) <= high for c in text for low, high in fonts._SHAPING_RANGES):
        raise ValueError(
            "Text in a script whose letters have to be joined or placed (Arabic, Hebrew, Hindi, "
            "Thai and similar) can't be written into a PDF here."
        )
    names = fonts._font_setup()
    body = names[1 if bold else 0]
    covered = fonts._register_font(body, "")
    runs = fonts._font_runs(
        unicodedata.normalize("NFC", text), covered, fonts._fallback_fonts(text, covered)
    )
    return [(name or body, part) for name, part in runs]


def width_of(runs, size: float) -> float:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    return sum(stringWidth(part, name, size) for name, part in runs)


def draw_runs(canvas, runs, x: float, y: float, size: float) -> None:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    for name, part in runs:
        canvas.setFont(name, size)
        canvas.drawString(x, y, part)
        x += stringWidth(part, name, size)


def as_form(writer: PdfWriter, width: float, height: float, draw) -> StreamObject:
    """What ``draw(canvas)`` draws on an area of that size, as a drawing to put on a page."""
    from reportlab.pdfgen.canvas import Canvas

    stream = io.BytesIO()
    canvas = Canvas(stream, pagesize=(max(width, 1), max(height, 1)), initialFontName="Helvetica")
    draw(canvas)
    canvas.showPage()
    canvas.save()
    page = PdfReader(stream).pages[0]
    form = packed(page.get_contents().get_data())
    for key, value in {
        "/Type": NameObject("/XObject"),
        "/Subtype": NameObject("/Form"),
        "/BBox": ArrayObject(map(FloatObject, (0, 0, width, height))),
        "/Resources": page["/Resources"].clone(writer),
    }.items():
        form[NameObject(key)] = value
    return form


def _balance(content: ContentStream) -> tuple[int, int]:
    """How many states the content restores without saving, and leaves saved."""
    early = depth = 0
    for _, operator in content.operations:
        if operator == b"q":
            depth += 1
        elif operator == b"Q":
            if depth:
                depth -= 1
            else:
                early += 1
    return early, depth


def put(writer: PdfWriter, page, *drawings: tuple[StreamObject, tuple]) -> None:
    """Draw each form, at the place its matrix gives, over what the page shows."""
    resources = DictionaryObject(_get(page.get("/Resources")) or {})
    named = DictionaryObject(_get(resources.get("/XObject")) or {})
    free = (name for n in count() if (name := f"/AlysisDrawing{n}") not in named)
    contents = page.get_contents()
    before, early, late = b"", 0, 0
    if contents is not None:
        before = contents.get_data()
        early, late = _balance(contents)
    changed = b"q\n" * (early + 1) + before + b"\nn\n" + b"Q\n" * (late + 1)
    for form, matrix in drawings:
        name = next(free)
        known = getattr(form, "indirect_reference", None)
        named[NameObject(name)] = known or writer._add_object(form)
        place = " ".join(f"{number:.4f}" for number in matrix)
        changed += f"q {place} cm {name} Do Q\n".encode()
    resources[NameObject("/XObject")] = named
    page[NameObject("/Resources")] = resources
    page[NameObject("/Contents")] = writer._add_object(packed(changed))


def _color(value: str | None, usual: str):
    from reportlab.lib.colors import toColor

    try:
        return toColor(value or usual)
    except ValueError as exc:
        raise ValueError(f"{value!r} is no color. Use a name such as red, or #CC0000.") from exc


def _placed(place: str, view: View, width: float, height: float) -> tuple[float, float]:
    """The bottom left corner of something of that size at a named place."""
    row, column = _place(place)
    x = {"left": _MARGIN, "center": (view.width - width) / 2, "right": view.width - _MARGIN - width}
    y = {"top": view.height - _MARGIN - height, "": (view.height - height) / 2, "bottom": _MARGIN}
    return x[column], y[row]


def _place(name: str) -> tuple[str, str]:
    words = name.lower().replace("-", " ").split()
    if words in (["top"], ["bottom"]):
        words.append("center")
    if (place := _PLACES.get(" ".join(words))) is None:
        raise ValueError(
            f"{name!r} is no place. Use top or bottom with left, center or right, or center."
        )
    return place


class Drawer:
    def __init__(self, writer: PdfWriter) -> None:
        self.writer = writer
        self.notes: list[str] = []
        # What the pages showed before the first drawing.
        self._pdf = pdfium.PdfDocument(saved(writer))

    def close(self) -> None:
        self._pdf.close()

    def _lines(self, number: int, view: View) -> list[tuple[str, Box]]:
        """Each letter of a page and where it is seen."""
        with closing(self._pdf[number - 1]) as page:
            chars, box = page_characters(page)
            return [
                (char, view.seen(at) if (at := box(n)) is not None else None)
                for n, char in enumerate(chars)
            ]

    def write(self, number: int, edit: dict) -> None:
        """Text or a picture beside words of the page, or at a place given in shares of it."""
        page = self.writer.pages[number - 1]
        view = View(page)
        letters = self._lines(number, view)
        anchor = next((key for key in ("after", "before", "below", "above") if key in edit), None)
        size = edit.get("size")
        beside = None
        if anchor:
            beside = self._find(letters, edit[anchor], number, edit.get("nth"))
            size = size or max(6.0, min(14.0, (beside.top - beside.bottom) * 1.04))
        size = float(size or 11)
        if "picture" in edit:
            self._picture(number, page, view, letters, edit, anchor, beside)
            return
        lines = [line_runs(line, edit.get("bold", False)) for line in edit["write"].split("\n")]
        width = max(width_of(line, size) for line in lines)
        leading = size * 1.25
        height = leading * (len(lines) - 1) + size
        gap = size * 0.35
        if anchor in ("after", "before"):
            x = beside.left - gap - width
            if anchor == "after":
                x = max(beside.right + gap, self._line_start(number, view, letters, beside) + 2)
            baseline = beside.bottom + (beside.top - beside.bottom) * 0.21
        elif anchor:
            x = beside.left
            below = beside.bottom - size
            baseline = below if anchor == "below" else beside.top + height - size + gap
        else:
            x, y = edit["at"]
            x, baseline = x * view.width, (1 - y) * view.height - size * 0.9
        if len(lines) == 1:
            baseline = self._above_a_line(number, view, x, x + width, baseline, size)
        color = _color(edit.get("color"), "black")

        def draw(canvas) -> None:
            canvas.setFillColor(color)
            for n, line in enumerate(lines):
                draw_runs(canvas, line, 0, height - size + size * 0.25 - n * leading, size)

        bottom = baseline - (height - size) - size * 0.25
        form = as_form(self.writer, width, height + size * 0.1, draw)
        put(self.writer, page, (form, multiply((1, 0, 0, 1, x, bottom), view.matrix)))
        self._look_around(
            number, view, letters, Box(x, bottom + size * 0.1, x + width, bottom + height)
        )

    def _picture(self, number: int, page, view: View, letters, edit: dict, anchor, beside) -> None:
        from PIL import Image, ImageOps
        from reportlab.lib.utils import ImageReader

        with Image.open(edit["picture"]) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGBA")
        image.thumbnail((1600, 1600))
        width = float(edit.get("width", 0.25)) * view.width
        height = width * image.height / image.width
        if anchor == "after":
            start = self._line_start(number, view, letters, beside)
            x, y = max(beside.right + 4, start), beside.bottom
        elif anchor == "before":
            x, y = beside.left - 4 - width, beside.bottom
        elif anchor == "above":
            x, y = beside.left, beside.top + 2
        elif anchor == "below":
            x, y = beside.left, beside.bottom - 2 - height
        else:
            x, y = edit["at"][0] * view.width, (1 - edit["at"][1]) * view.height - height

        def draw(canvas) -> None:
            canvas.drawImage(ImageReader(image), 0, 0, width, height, mask="auto")

        form = as_form(self.writer, width, height, draw)
        put(self.writer, page, (form, multiply((1, 0, 0, 1, x, y), view.matrix)))
        if min(x, y) < 0 or x + width > view.width or y + height > view.height:
            self.notes.append("The picture reaches over the edge of the page.")

    def _shapes(self, number: int, view: View) -> list[Box]:
        with closing(self._pdf[number - 1]) as page:
            kinds = (raw.FPDF_PAGEOBJ_PATH,)
            return [view.seen(Box(*thing.get_bounds())) for thing in page.get_objects(kinds)]

    def _line_start(self, number: int, view: View, letters, beside: Box) -> float:
        """Where the line to write on begins after a label; 0 when there is none."""
        height = beside.top - beside.bottom
        lines = [box for char, box in letters if box and char in "_.\u2026"]
        lines += [
            box
            for box in self._shapes(number, view)
            if box.top - box.bottom < 0.2 * height and box.right - box.left > 2 * height
        ]
        starts = [
            line.left
            for line in lines
            if beside.bottom - 0.8 * height < line.top < beside.top
            and beside.right - 1 <= line.left < beside.right + view.width / 3
        ]
        between = [
            box.left
            for char, box in letters
            if box
            and not char.isspace()
            and char not in "_.\u2026"
            and box.left >= beside.right - 1
            and box.bottom < (beside.top + beside.bottom) / 2 < box.top
        ]
        start = min(starts, default=0.0)
        return 0.0 if start > min(between, default=math.inf) else start

    def _above_a_line(
        self, number: int, view: View, left: float, right: float, baseline: float, size: float
    ) -> float:
        """The baseline, lifted when a printed line would run through the letters or touch them."""
        lines = [
            box.top
            for box in self._shapes(number, view)
            if box.top - box.bottom < 0.2 * size
            and box.right - box.left > 2 * size
            and min(box.right, right) > max(box.left, left)
            and -0.27 * size < box.top - baseline < 0.75 * size
        ]
        return max(lines) + 0.27 * size if lines else baseline

    def tick(self, number: int, edit: dict) -> None:
        """A cross in the printed box that stands beside the words."""
        page = self.writer.pages[number - 1]
        view = View(page)
        letters = self._lines(number, view)
        beside = self._find(letters, edit["tick"], number, edit.get("nth"))
        height = beside.top - beside.bottom
        middle = (beside.top + beside.bottom) / 2
        boxes = [box for char, box in letters if box and char in _BOX_SIGNS]
        boxes += self._shapes(number, view)
        near = [
            (max(box.left - beside.right, beside.left - box.right), box)
            for box in boxes
            if 0.4 * height < box.top - box.bottom < 2.5 * height
            and 0.6 < (box.right - box.left) / (box.top - box.bottom) < 1.7
            and box.bottom < middle < box.top
        ]
        near = [(gap, box) for gap, box in near if -0.2 * height < gap < 4 * height]
        if not near:
            raise ValueError(
                f"No box to tick was found beside {edit['tick']!r} on page {number}. Write an X "
                "with at instead, and look at the page."
            )
        box = min(near)[1]
        inset = (box.top - box.bottom) * 0.18

        def draw(canvas) -> None:
            width, height = box.right - box.left, box.top - box.bottom
            canvas.setLineWidth(max(0.9, height / 9))
            canvas.setLineCap(1)
            canvas.line(inset, inset, width - inset, height - inset)
            canvas.line(inset, height - inset, width - inset, inset)

        form = as_form(self.writer, box.right - box.left, box.top - box.bottom, draw)
        put(self.writer, page, (form, multiply((1, 0, 0, 1, box.left, box.bottom), view.matrix)))

    def _find(self, letters, wanted: str, number: int, nth: int | None) -> Box:
        found = []
        for _, first, last in Words([wanted]).spans([char for char, _ in letters]):
            # The sign after a label, such as a colon, belongs to it.
            while last + 1 < len(letters) and letters[last + 1][0] in ":.*)" and letters[last + 1][1]:  # fmt: skip
                last += 1
            boxes = [box for _, box in letters[first : last + 1] if box]
            if boxes:
                line = [box for box in boxes if box.top > boxes[-1].bottom and box.bottom < boxes[-1].top]  # fmt: skip
                found.append(
                    Box(
                        min(box.left for box in line),
                        min(box.bottom for box in line),
                        max(box.right for box in line),
                        max(box.top for box in line),
                    )
                )
        if not found:
            raise ValueError(
                f"{wanted!r} is not in the text of page {number}. Use words that stand there, or "
                "give the place with at."
            )
        if nth is None and len(found) > 1:
            raise ValueError(
                f"{wanted!r} is on page {number} {len(found)} times. Say which one with nth, "
                "counted from 1, or give more of its words."
            )
        if nth is not None and not 1 <= nth <= len(found):
            raise ValueError(f"{wanted!r} is on page {number} only {len(found)} times.")
        return found[(nth or 1) - 1]

    def _look_around(self, number: int, view: View, letters, place: Box) -> None:
        under = "".join(
            char
            for char, box in letters
            if box and box.meets(place) and not char.isspace() and char not in "_.…"
        )
        if under:
            self.notes.append(f"On page {number} the new text lies over {under[:40]!r}.")
        if place.left < 0 or place.right > view.width or place.bottom < 0:
            self.notes.append(f"On page {number} the new text reaches over the edge of the page.")

    def stamp(self, numbers: list[int], edit: dict) -> None:
        text = edit["stamp"]
        color = _color(edit.get("color"), "#CC0000")
        for number in numbers:
            page = self.writer.pages[number - 1]
            view = View(page)
            runs = line_runs(text, bold=True)
            place = edit.get("place")
            size = edit.get("size")
            if place is None:
                # Across the page, so light that everything under it can be read.
                angle = math.atan2(view.height, view.width)
                diagonal = math.hypot(view.width, view.height)
                size = float(size or min(110, 0.62 * diagonal / max(width_of(runs, 1), 0.1)))
                width = width_of(runs, size)

                def draw(canvas, runs=runs, view=view, width=width, size=size, angle=angle):
                    canvas.setFillColor(color)
                    canvas.setFillAlpha(0.25)
                    canvas.translate(view.width / 2, view.height / 2)
                    canvas.rotate(math.degrees(angle))
                    draw_runs(canvas, runs, -width / 2, -size * 0.35, size)

                form = as_form(self.writer, view.width, view.height, draw)
                put(self.writer, page, (form, view.matrix))
                continue
            size = float(size or 22)
            pad = size * 0.4
            width, height = width_of(runs, size) + 2 * pad, size + 2 * pad
            x, y = _placed(place, view, width, height)

            def draw(canvas, runs=runs, size=size, pad=pad, width=width, height=height):
                canvas.setFillColor(color)
                canvas.setStrokeColor(color)
                canvas.setLineWidth(size / 11)
                canvas.roundRect(size / 20, size / 20, width - size / 10, height - size / 10, size / 5)  # fmt: skip
                draw_runs(canvas, runs, pad, pad + size * 0.14, size)

            form = as_form(self.writer, width, height, draw)
            put(self.writer, page, (form, multiply((1, 0, 0, 1, x, y), view.matrix)))
            self._look_around(number, view, self._lines(number, view), Box(x, y, x + width, y + height))  # fmt: skip

    def page_numbers(self, numbers: list[int], edit: dict) -> None:
        pattern = edit["page_numbers"]
        if "{page}" not in pattern:
            raise ValueError('page_numbers needs {page} in its text, as in "{page} / {pages}".')
        first = edit.get("first", 1)
        size = float(edit.get("size") or 9)
        for n, number in enumerate(numbers):
            text = pattern.replace("{page}", str(first + n))
            text = text.replace("{pages}", str(first + len(numbers) - 1))
            page = self.writer.pages[number - 1]
            view = View(page)
            runs = line_runs(text)
            width = width_of(runs, size)
            x, y = _placed(edit.get("place", "bottom center"), view, width, size)

            def draw(canvas, runs=runs) -> None:
                draw_runs(canvas, runs, 0, size * 0.25, size)

            form = as_form(self.writer, width, size * 1.1, draw)
            put(self.writer, page, (form, multiply((1, 0, 0, 1, x, y), view.matrix)))
            self._look_around(number, view, self._lines(number, view), Box(x, y, x + width, y + size))  # fmt: skip
