"""The paragraphs, tables and pictures of a PDF, found from where its words and lines stand.

A PDF holds letters at places, no paragraphs and no tables. What belongs together shows only in
the distances and in the lines drawn between: this is where they are read. Nothing a page says is
dropped here. What fits no paragraph or table is kept beside them.
"""

from __future__ import annotations

import ctypes
import itertools
import re
import statistics
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from .right_to_left import has_right_to_left, reading_order

_SOFT_HYPHENS = "\u0002\ufffe\u00ad"
#: Written by PDFium for a hyphen where a line ends: one of the word, or of the line only.
_LINE_END = "\u00ad"
_BULLETS = "•◦▪▫●○■□‣⁃∙·➢➤✓✔\uf0b7\uf0a7\uf0d8"
_NUMBERED = re.compile(r"(?:\d{1,3}|[a-zA-Z])[.)]$")
_LABEL = re.compile(
    rf"[{_BULLETS}\-–*]|\(?(?:\d{{1,3}}|[^\W\d_]|[ivxlcIVXLC]{{1,5}})(?:[.)]\d{{0,3}})+"
)
_MOST_OBJECTS = 40_000


@dataclass(frozen=True)
class Style:
    size: float
    bold: bool = False
    italic: bool = False
    color: str | None = None
    link: str | None = None


@dataclass
class Word:
    text: str
    left: float
    top: float
    right: float
    bottom: float
    style: Style
    space_after: bool = False

    @property
    def middle(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass
class Line:
    words: list[Word]

    def __post_init__(self) -> None:
        self.words.sort(key=lambda word: word.left)
        self.left = self.words[0].left
        self.right = max(word.right for word in self.words)
        self.top = min(word.top for word in self.words)
        self.bottom = max(word.bottom for word in self.words)
        self.size = max(word.style.size for word in self.words)

    def runs(self) -> list[tuple[str, Style]]:
        """The line's words as they are read, in pieces of one style."""
        if has_right_to_left("".join(word.text for word in self.words)):
            return [(_from_right(self.words), self.words[0].style)]
        runs: list[tuple[str, Style]] = []
        for word, after in itertools.zip_longest(self.words, self.words[1:]):
            text = word.text + (" " if after and _apart(word, after) else "")
            if runs and runs[-1][1] == word.style:
                runs[-1] = (runs[-1][0] + text, word.style)
            else:
                runs.append((text, word.style))
        return runs

    @property
    def text(self) -> str:
        return "".join(text for text, _ in self.runs())


@dataclass(frozen=True)
class Counted:
    """A line with the page's number: "Page 3 of 12" is "Page ", " of ", "12" and nothing after."""

    before: str
    between: str = ""
    total: str = ""
    after: str = ""


@dataclass
class Paragraph:
    runs: list[tuple[str, Style]]
    top: float
    bottom: float
    left: float
    right: float
    align: str = "left"
    bullet: bool = False
    full: bool = False  # Its last line reaches the edge, so it may go on on the next page.
    level: int = 0  # A heading's, from 1.
    counted: Counted | None = None  # At a page's edge: the line's wording around the number.

    @property
    def text(self) -> str:
        return "".join(text for text, _ in self.runs)

    @property
    def size(self) -> float:
        return max(style.size for _, style in self.runs)


@dataclass
class Table:
    rows: list[list[str]]
    top: float
    bottom: float
    lines: list[Line] = field(default_factory=list)  # Of a table that has no lines of its own.
    edges: list[float] = field(default_factory=list)  # Between its columns.
    rules: list[float] = field(default_factory=list)  # Drawn between its rows.
    # How many columns and rows each cell takes; 0 where another cell reaches.
    spans: list[list[tuple[int, int]]] = field(default_factory=list)
    heading: bool = False
    pages: list[int] = field(default_factory=list)


@dataclass
class Picture:
    box: tuple[float, float, float, float]  # left, top, right, bottom as the page is shown
    drawn: bool = False  # Lines and shapes, not an image.

    @property
    def top(self) -> float:
        return self.box[1]

    @property
    def bottom(self) -> float:
        return self.box[3]


@dataclass
class Page:
    number: int
    width: float
    height: float
    items: list  # Paragraph, Table, Picture, from top to bottom
    top_edge: list[Paragraph] = field(default_factory=list)
    bottom_edge: list[Paragraph] = field(default_factory=list)
    sideways: list[str] = field(default_factory=list)
    has_text: bool = True
    drawings_left_out: bool = False
    fonts: Counter = field(default_factory=Counter)  # Letters in each
    notes: list[str] = field(default_factory=list)  # Comments that people put on the page.


# Reading the page.


def _shown(page) -> Callable[[float, float, float, float], tuple[float, float, float, float]]:
    """Turns a box of the PDF into left, top, right, bottom of the page as it is shown."""
    left, bottom, right, top = page.get_bbox()
    turned = page.get_rotation()

    def shown(x0, y0, x1, y1):
        if turned == 90:
            return y0 - bottom, x0 - left, y1 - bottom, x1 - left
        if turned == 180:
            return right - x1, y0 - bottom, right - x0, y1 - bottom
        if turned == 270:
            return top - y1, right - x1, top - y0, right - x0
        return x0 - left, top - y1, x1 - left, top - y0

    return shown


def _links(raw, page, shown) -> list[tuple[tuple[float, float, float, float], str]]:
    found = []
    position = ctypes.c_int(0)
    link = raw.FPDF_LINK()
    while len(found) < 2_000 and raw.FPDFLink_Enumerate(
        page.raw, ctypes.byref(position), ctypes.byref(link)
    ):
        action = raw.FPDFLink_GetAction(link)
        rect = raw.FS_RECTF()
        if not action or not raw.FPDFLink_GetAnnotRect(link, ctypes.byref(rect)):
            continue
        size = raw.FPDFAction_GetURIPath(page.pdf.raw, action, None, 0)
        if not 1 < size < 2_000:
            continue
        buffer = ctypes.create_string_buffer(size)
        raw.FPDFAction_GetURIPath(page.pdf.raw, action, buffer, size)
        url = buffer.value.decode("utf-8", "replace")
        if re.match(r"(?:https?|mailto):\S+$", url):
            found.append((shown(rect.left, rect.bottom, rect.right, rect.top), url))
    return found


def _words(page, fonts: Counter) -> tuple[list[Word], list[str]]:
    """The page's words with their places, and the text that isn't written from left to right."""
    import pypdfium2.raw as raw

    shown = _shown(page)
    turned = page.get_rotation()
    links = _links(raw, page, shown)
    textpage = page.get_textpage()
    try:
        words, sideways = [], []
        letters: list[tuple[str, tuple, Style]] = []
        aside, half = "", 0
        styles: dict[tuple, Style] = {}
        drawn: dict[tuple, list[tuple]] = {}
        again: list[int] = []  # Which of the word's letters stand there already.

        def end_word(space: bool = False) -> None:
            # One letter over the same one is chance; half of a word is text drawn twice.
            if 2 * len(again) >= len(letters):
                for place in reversed(again):
                    del letters[place]
            if letters:
                words.append(_word(letters, space))
                letters.clear()
            again.clear()

        for index in range(max(0, raw.FPDFText_CountChars(textpage))):
            code = raw.FPDFText_GetUnicode(textpage, index)
            if 0xD800 <= code < 0xDC00:
                half = code  # A character beyond the first 65,536 comes in two parts.
                continue
            if half and 0xDC00 <= code < 0xE000:
                code = 0x10000 + (half - 0xD800 << 10) + code - 0xDC00
            half = 0
            char = chr(code) if 0 < code <= sys.maxunicode else ""
            if char and char in _SOFT_HYPHENS:
                if letters:
                    letters.append((_LINE_END, *letters[-1][1:]))
                continue
            if not char or char.isspace() or raw.FPDFText_IsGenerated(textpage, index) == 1:
                end_word(space=bool(char) and char not in "\r\n")
                if aside and not aside.endswith(" "):
                    aside += " "
                continue
            angle = round(raw.FPDFText_GetCharAngle(textpage, index) * 57.2958) % 360
            if (
                min((angle + turned) % 360, -(angle + turned) % 360) > 5
                and min((angle - turned) % 360, -(angle - turned) % 360) > 5
            ):
                end_word()
                aside += char
                continue
            if aside:
                sideways.append(aside.strip())
                aside = ""
            rect = raw.FS_RECTF()
            if not raw.FPDFText_GetLooseCharBox(textpage, index, ctypes.byref(rect)):
                continue
            box = shown(*_whole_height(raw, textpage, index, rect))
            # A ligature is one sign for two letters, which can be the same one: "ff", "tt".
            joined = letters and letters[-1][:2] == (char, box)
            repeated = not joined and _drawn_again(drawn, char, box)
            style = _style(raw, textpage, index, box, styles, fonts)
            if letters and _starts_anew(letters[-1], char, box, style):
                end_word()
            if repeated:
                again.append(len(letters))
            letters.append((char, box, style))
        end_word()
        if aside:
            sideways.append(aside.strip())
    finally:
        textpage.close()
    for area, url in links:
        for word in words:
            if area[0] <= (word.left + word.right) / 2 <= area[2] and (
                area[1] <= word.middle <= area[3]
            ):
                word.style = replace(word.style, link=url)
    return words, [text for text in sideways if text]


def _whole_height(raw, textpage, index: int, rect) -> tuple[float, float, float, float]:
    """The letter's box from the top to the bottom of its line.

    Some fonts don't say how high they are. Then the box is only as high as the ink, and a comma
    would stand on a line of its own.
    """
    left, right = sorted((rect.left, rect.right))
    bottom, top = sorted((rect.bottom, rect.top))
    matrix = raw.FS_MATRIX()
    x, y = ctypes.c_double(), ctypes.c_double()
    if raw.FPDFText_GetMatrix(textpage, index, ctypes.byref(matrix)) and (
        raw.FPDFText_GetCharOrigin(textpage, index, ctypes.byref(x), ctypes.byref(y))
    ):
        size = raw.FPDFText_GetFontSize(textpage, index)
        up, over = size * matrix.d, size * matrix.c
        high = right - left if abs(over) > abs(up) else top - bottom
        if high < 0.75 * max(abs(up), abs(over)):
            for part in (0.85, -0.2):
                left, right = min(left, x.value + part * over), max(right, x.value + part * over)
                bottom, top = min(bottom, y.value + part * up), max(top, y.value + part * up)
    return left, bottom, right, top


def _drawn_again(drawn: dict[tuple, list[tuple]], char: str, box: tuple) -> bool:
    """Whether the letter stands there already: bold and shadows are often text drawn twice."""
    height = box[3] - box[1]
    across = max(0.3 * (box[2] - box[0]), 0.04 * height)
    down = 0.12 * height
    cell = 8.0
    for column in {at // cell for at in (box[0] - across, box[0], box[0] + across)}:
        for row in {at // cell for at in (box[1] - down, box[1], box[1] + down)}:
            for left, top, other in drawn.get((char, column, row), ()):
                if (
                    abs(left - box[0]) <= across
                    and abs(top - box[1]) <= down
                    and abs(other - height) <= down
                ):
                    return True
    drawn.setdefault((char, box[0] // cell, box[1] // cell), []).append((box[0], box[1], height))
    return False


def _added(page) -> tuple[list[Word], list[str]]:
    """What was typed into the page's form fields, at its place, and the notes on the page."""
    import pypdfium2.raw as raw

    from .pdf_reading import MAX_ANNOTATIONS, _string

    shown = _shown(page)
    form = page.formenv
    words: list[Word] = []
    notes: list[str] = []
    for index in range(min(raw.FPDFPage_GetAnnotCount(page), MAX_ANNOTATIONS)):
        annotation = raw.FPDFPage_GetAnnot(page, index)
        if not annotation:
            continue
        try:
            kind = raw.FPDFAnnot_GetSubtype(annotation)
            rect = raw.FS_RECTF()
            if raw.FPDFAnnot_GetFlags(annotation) & raw.FPDF_ANNOT_FLAG_HIDDEN:
                continue
            if not raw.FPDFAnnot_GetRect(annotation, ctypes.byref(rect)):
                continue
            box = shown(rect.left, rect.bottom, rect.right, rect.top)
            if kind == raw.FPDF_ANNOT_WIDGET and form:
                field_kind = raw.FPDFAnnot_GetFormFieldType(form, annotation)
                if field_kind in (raw.FPDF_FORMFIELD_CHECKBOX, raw.FPDF_FORMFIELD_RADIOBUTTON):
                    text = "☒" if raw.FPDFAnnot_IsChecked(form, annotation) else "☐"
                elif field_kind in (
                    raw.FPDF_FORMFIELD_TEXTFIELD,
                    raw.FPDF_FORMFIELD_COMBOBOX,
                    raw.FPDF_FORMFIELD_LISTBOX,
                ):
                    text = _string(raw.FPDFAnnot_GetFormFieldValue, form, annotation)
                else:
                    continue
                words += _placed(text, box)
            elif kind == raw.FPDF_ANNOT_FREETEXT:
                words += _placed(
                    _string(raw.FPDFAnnot_GetStringValue, annotation, b"Contents"), box
                )
            elif kind not in (raw.FPDF_ANNOT_LINK, raw.FPDF_ANNOT_POPUP, raw.FPDF_ANNOT_WIDGET):
                notes.append(_string(raw.FPDFAnnot_GetStringValue, annotation, b"Contents"))
        finally:
            raw.FPDFPage_CloseAnnot(annotation)
    return words, [note for note in notes if note]


def _placed(text: str, box: tuple[float, float, float, float]) -> list[Word]:
    """The words of a field about where they are shown: only the field's own place is known."""
    left, top, right, bottom = box
    size = min(11.0, max(4.0, 0.75 * (bottom - top)))
    style = Style(size=round(size * 2) / 2)
    height = 1.2 * size
    x, y = left + 2, top + 1 if bottom - top > 2.5 * size else (top + bottom - height) / 2
    words = []
    for word in text.split():
        width = 0.5 * size * len(word)
        if words and x + width > right:
            x, y = left + 2, y + height
        words.append(Word(word, x, y, x + width, y + height, style, True))
        x += width + 0.25 * size
    return words


def _style(raw, textpage, index: int, box, known: dict, fonts: Counter) -> Style:
    size = box[3] - box[1]
    flags = ctypes.c_int(0)
    name = ctypes.create_string_buffer(128)
    raw.FPDFText_GetFontInfo(textpage, index, name, 128, ctypes.byref(flags))
    red, green, blue, alpha = (ctypes.c_uint(0) for _ in range(4))
    raw.FPDFText_GetFillColor(
        textpage, index, *(ctypes.byref(part) for part in (red, green, blue, alpha))
    )
    fonts[name.value] += 1
    stated = raw.FPDFText_GetFontSize(textpage, index)
    # The stated size leaves out how the text is scaled when it is drawn; the box has it.
    size = stated if stated > 1 and size / 2 < stated < size * 1.5 else size / 1.2
    parts = (red.value, green.value, blue.value)
    key = (
        round(size * 2) / 2,
        name.value,
        flags.value,
        raw.FPDFText_GetFontWeight(textpage, index),
        parts,
    )
    if key not in known:
        font = name.value.decode("utf-8", "replace").lower()
        plain = max(parts) < 80 or min(parts) > 225
        known[key] = Style(
            size=max(key[0], 1.0),
            bold=key[3] >= 600 or "bold" in font or "black" in font or bool(key[2] & 1 << 18),
            italic=bool(key[2] & 1 << 6) or "italic" in font or "oblique" in font,
            color=None if plain else "{:02X}{:02X}{:02X}".format(*parts),
        )
    return known[key]


def _starts_anew(before, char: str, box, style: Style) -> bool:
    """Whether a letter belongs to another word than the one drawn before it."""
    _, last, last_style = before
    if unicodedata.category(char) == "Mn":
        return False
    size = max(style.size, 1)
    if min(last[3], box[3]) - max(last[1], box[1]) < 0.4 * min(last[3] - last[1], box[3] - box[1]):
        return True
    if style != last_style:
        return True
    return max(box[0] - last[2], last[0] - box[2]) > 0.25 * size


def _word(letters: list, space: bool) -> Word:
    text = "".join(char for char, _, _ in letters)
    if has_right_to_left(text):
        letters = [
            item
            for _, group in itertools.groupby(
                sorted(_with_marks(letters), key=lambda item: item[1][0]), key=lambda item: item
            )
            for item in group
        ]
        text = "\0".join(char for char, _, _ in letters)  # Clusters, from left to right as drawn.
    boxes = [box for _, box, _ in letters]
    return Word(
        text,
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
        letters[0][2],
        space,
    )


def _with_marks(letters: list) -> list:
    clusters: list = []
    for char, box, style in letters:
        if clusters and unicodedata.category(char) == "Mn":
            clusters[-1] = (clusters[-1][0] + char, *clusters[-1][1:])
        else:
            clusters.append((char, box, style))
    return clusters


def _apart(one: Word, other: Word) -> bool:
    gap = other.left - one.right
    return gap > 0.15 * one.style.size or (one.space_after and gap > -0.1 * one.style.size)


def _from_right(words: list[Word]) -> str:
    drawn: list[str] = []
    for word, after in itertools.zip_longest(words, words[1:]):
        drawn += word.text.split("\0") if has_right_to_left(word.text) else list(word.text)
        if after and _apart(word, after):
            drawn.append(" ")
    return reading_order([cluster for cluster in drawn if cluster])


def _lines(words: Iterable[Word]) -> list[Line]:
    """Words that stand side by side, from the top of the page down."""
    rows: list[list[Word]] = []
    for word in sorted(words, key=lambda word: word.middle):
        for row in reversed(rows[-4:]):
            middle = statistics.fmean(other.middle for other in row[-6:])
            height = min(word.bottom - word.top, row[-1].bottom - row[-1].top)
            if abs(word.middle - middle) < 0.4 * height:
                row.append(word)
                break
        else:
            rows.append([word])
    return sorted((Line(row) for row in rows), key=lambda line: line.top + line.bottom)


# Lines and shapes.


@dataclass
class _Drawn:
    across: list[tuple[float, float, float]] = field(default_factory=list)  # y, from x, to x
    down: list[tuple[float, float, float]] = field(default_factory=list)  # x, from y, to y
    shapes: list[tuple[float, float, float, float]] = field(default_factory=list)
    images: list[tuple[float, float, float, float]] = field(default_factory=list)


def _drawn(page) -> _Drawn:
    import pypdfium2.raw as raw

    shown = _shown(page)
    width, height = page.get_size()
    found = _Drawn()
    kinds = (raw.FPDF_PAGEOBJ_PATH, raw.FPDF_PAGEOBJ_IMAGE, raw.FPDF_PAGEOBJ_SHADING)
    objects = page.get_objects(filter=kinds, max_depth=6)
    for item in itertools.islice(objects, _MOST_OBJECTS):
        bounds, inside = item.get_bounds(), item.container
        while inside is not None:  # Its places are those of the drawing that holds it.
            bounds = inside.get_matrix().on_rect(*bounds)
            inside = inside.container
        box = shown(*bounds)
        left, top, right, bottom = (
            max(box[0], 0),
            max(box[1], 0),
            min(box[2], width),
            min(box[3], height),
        )
        if right < left or bottom < top:
            continue
        if item.type == raw.FPDF_PAGEOBJ_IMAGE:
            found.images.append((left, top, right, bottom))
            continue
        wide, high = right - left, bottom - top
        if wide > 0.95 * width and high > 0.95 * height:
            continue  # The colour of the page.
        if high <= 2.5 and wide > 4:
            found.across.append(((top + bottom) / 2, left, right))
        elif wide <= 2.5 and high > 4:
            found.down.append(((left + right) / 2, top, bottom))
        elif item.type == raw.FPDF_PAGEOBJ_PATH and _square(raw, item):
            found.across += [(top, left, right), (bottom, left, right)]
            found.down += [(left, top, bottom), (right, top, bottom)]
        elif wide > 2 and high > 2:
            found.shapes.append((left, top, right, bottom))
    return found


def _square(raw, item) -> bool:
    """Whether a path has only corners of its box: a rectangle, such as a cell."""
    count = raw.FPDFPath_CountSegments(item.raw)
    if not 4 <= count <= 6:
        return False
    xs, ys = set(), set()
    for index in range(count):
        segment = raw.FPDFPath_GetPathSegment(item.raw, index)
        if raw.FPDFPathSegment_GetType(segment) == raw.FPDF_SEGMENT_BEZIERTO:
            return False
        x, y = ctypes.c_float(), ctypes.c_float()
        raw.FPDFPathSegment_GetPoint(segment, ctypes.byref(x), ctypes.byref(y))
        xs.add(round(x.value, 1))
        ys.add(round(y.value, 1))
    return len(xs) == 2 and len(ys) == 2


def _merged(places: Iterable[float], within: float = 3.0) -> list[float]:
    """Places that are nearly the same, as one."""
    groups: list[list[float]] = []
    for place in sorted(places):
        if groups and place - groups[-1][-1] <= within:
            groups[-1].append(place)
        else:
            groups.append([place])
    return [statistics.fmean(group) for group in groups]


def _grids(drawn: _Drawn) -> list[tuple[list, list]]:
    """The lines across and down that cross each other, one pair of lists for each grid."""
    lines = [("across", line) for line in drawn.across] + [("down", line) for line in drawn.down]
    group = list(range(len(lines)))

    def root(index: int) -> int:
        while group[index] != index:
            group[index] = group[group[index]]
            index = group[index]
        return index

    down = sorted(range(len(drawn.across), len(lines)), key=lambda index: lines[index][1][0])
    places = [lines[index][1][0] for index in down]
    from bisect import bisect_left, bisect_right

    steps = 0
    for index, (y, begin, end) in enumerate(drawn.across):
        for other in down[bisect_left(places, begin - 3) : bisect_right(places, end + 3)]:
            steps += 1
            if steps > 2_000_000:
                return []
            _, upper, lower = lines[other][1]
            if upper - 3 <= y <= lower + 3:
                group[root(other)] = root(index)
    grids: dict[int, tuple[list, list]] = {}
    for index, (kind, line) in enumerate(lines):
        grids.setdefault(root(index), ([], []))[kind == "down"].append(line)
    return [grid for grid in grids.values() if len(grid[0]) > 1 and len(grid[1]) > 1]


def _ruled_table(
    grid: tuple[list, list], words: list[Word]
) -> tuple[Table | Picture, list[Word]] | None:
    """A table whose cells are drawn, with the words in them; a picture when it is a chart."""
    across, down = grid
    ys, xs = _merged(line[0] for line in across), _merged(line[0] for line in down)
    if len(xs) < 3 or len(ys) < 3 or len(xs) > 200:
        return None
    inside = [
        word
        for word in words
        if xs[0] - 1 <= (word.left + word.right) / 2 <= xs[-1] + 1
        and ys[0] - 1 <= word.middle <= ys[-1] + 1
    ]
    if not inside:
        return None

    def crossed(lines, place: float, middle: float) -> bool:
        return any(
            abs(line[0] - place) <= 3.5 and line[1] - 1 <= middle <= line[2] + 1 for line in lines
        )

    columns, count = range(len(xs) - 1), len(ys) - 1
    between = [
        [crossed(down, x, (upper + lower) / 2) for x in xs]
        for upper, lower in itertools.pairwise(ys)
    ]
    crossings = sum(map(sum, between)) / (len(xs) * count)
    held: list[list[list[Word]]] = [[[] for _ in columns] for _ in range(count)]
    for word in inside:
        row = max(0, min(count - 1, sum(y <= word.middle for y in ys) - 1))
        middle = (word.left + word.right) / 2
        column = max(0, min(columns[-1], sum(x <= middle for x in xs) - 1))
        while column and not between[row][column]:
            column -= 1
        held[row][column].append(word)
    full = sum(bool(cell) for row in held for cell in row) / (len(columns) * count)
    if count * len(columns) >= 20 and crossings < 0.5 and full < 0.3:
        # Boxes that share no columns, with little in them: the bars of a chart.
        return Picture((xs[0], ys[0], xs[-1], ys[-1]), drawn=True), inside
    # How many columns each cell takes, and how many rows; nothing where another cell reaches.
    wide = [
        [
            next(
                (n for n in range(1, len(xs) - column) if between[row][column + n]),
                len(xs) - 1 - column,
            )
            if not column or between[row][column]
            else 0
            for column in columns
        ]
        for row in range(count)
    ]
    high = [[int(width > 0) for width in row] for row in wide]
    for column in columns:
        top = 0
        for row in range(1, count):
            middle = (xs[column] + xs[column + max(1, wide[row][column])]) / 2
            if (
                wide[row][column]
                and wide[row][column] == wide[top][column]
                and not crossed(across, ys[row], middle)
                and _is_one(held[top][column], held[row][column])
            ):
                held[top][column] += held[row][column]
                held[row][column] = []
                high[top][column] += 1
                high[row][column] = 0
            else:
                top = row
    rows: list[list[str]] = []
    spans: list[list[tuple[int, int]]] = []
    for row in range(count):
        parts = _rows_without_lines(held[row])
        for cells in parts:
            rows.append([_cell_text(cell) for cell in cells])
            spans.append(
                [
                    (wide[row][column] if high[row][column] else 0, high[row][column])
                    if len(parts) == 1
                    else (wide[row][column], int(wide[row][column] > 0))
                    for column in columns
                ]
            )
    filled = {column for column in columns if any(row[column] for row in rows)}
    if len(filled) < 2 or sum(any(row) for row in rows) < 2:
        return None
    # Lines close together, as around a cell with a frame of its own, leave narrow empty columns.
    kept = [column for column in columns if column in filled or xs[column + 1] - xs[column] > 8]
    keep_rows = [row for row in range(len(rows)) if any(rows[row])]
    spans = [
        [
            (
                sum(column <= other < column + spans[row][column][0] for other in kept),
                sum(row <= other < row + spans[row][column][1] for other in keep_rows),
            )
            for column in kept
        ]
        for row in keep_rows
    ]
    rows = [[rows[row][column] for column in kept] for row in keep_rows]
    return Table(rows, ys[0], ys[-1], edges=xs, spans=spans), inside


def _is_one(above: list[Word], below: list[Word]) -> bool:
    """Whether two places without a line between them hold one text, and not one each."""
    if not above or not below:
        return True
    last, first = _lines(above)[-1], _lines(below)[0]
    return first.top - last.bottom < 0.6 * last.size and not (_amount(last) and _amount(first))


def _amount(line: Line) -> bool:
    return len(line.text) <= 20 and any(char.isdigit() for char in line.text)


def _rows_without_lines(cells: list[list[Word]]) -> list[list[list[Word]]]:
    """The rows in one row of a grid: only the columns of some tables have lines between them."""
    lines = _lines([word for cell in cells for word in cell])
    if len(lines) < 3:
        return [cells]
    of = {id(word): column for column, cell in enumerate(cells) for word in cell}
    rows: list[list[list[Word]]] = []
    for line in lines:
        rows.append([[] for _ in cells])
        for word in line.words:
            rows[-1][of[id(word)]].append(word)
    several = sum(sum(map(bool, row)) > 1 for row in rows)
    amounts = max(
        sum(_amount(Line(list(row[column]))) for row in rows if row[column])
        for column in range(len(cells))
    )
    return rows if several >= 3 and several >= 0.6 * len(rows) <= amounts else [cells]


# Tables that show only in how their words stand.


def _gaps(line: Line) -> int:
    """How many wide gaps a line has, as between the cells of a row."""
    gaps = [after.left - word.right for word, after in itertools.pairwise(line.words)]
    if not gaps:
        return 0
    # In a line stretched to the edge of the page all gaps are wide, and all are alike.
    usual = min(gaps)
    wide = 1.1 * line.size
    if len(gaps) > 1 and usual < 2.5 * line.size:
        wide = max(wide, 1.7 * usual)
    return sum(gap > wide for gap in gaps)


def _edges(lines: list[Line]) -> list[tuple[float, float]]:
    """The strips between a block's words where nothing stands, from top to bottom."""
    size = statistics.median(line.size for line in lines)
    # A line in one piece, such as a heading over a part of the table, says nothing about columns.
    lines = [line for line in lines if _gaps(line)] or lines
    ends: list[tuple[float, int]] = []
    for line in lines:
        # Words of one cell belong together: only gaps wider than a space can part columns.
        begin = line.words[0].left
        for word, after in itertools.zip_longest(line.words, line.words[1:]):
            if after is None or after.left - word.right > 0.5 * size:
                ends += [(begin, 1), (word.right, -1)]
                begin = after.left if after else begin
    ends.sort(key=lambda end: (end[0], -end[1]))
    allowed = len(lines) // 15  # A few may run over a gap, such as a heading over two columns.
    edges: list[tuple[float, float]] = []
    over, since = 0, None
    for place, change in ends:
        before, over = over, over + change
        if before > allowed >= over:
            since = place
        elif before <= allowed < over and since is not None:
            if place - since > 0.5 * size:
                edges.append((since, place))
            since = None
    return edges


def _cells(line: Line, edges: list[tuple[float, float]]) -> list[list[Word]]:
    cells: list[list[Word]] = [[] for _ in range(len(edges) + 1)]
    last, column = None, 0
    for word in line.words:
        gap = word.left - last.right if last else 0
        if (
            last is None
            or gap > 0.5 * word.style.size
            # Headings of narrow columns stand close together, with the strip between them.
            or any(begin < word.left and last.right < end for begin, end in edges)
        ):
            middle = (word.left + word.right) / 2
            column = max(column, sum((begin + end) / 2 <= middle for begin, end in edges))
        cells[column].append(word)
        last = word
    return cells


def _aligned_blocks(lines: list[Line], rules: list[float]) -> list[tuple[int, int]]:
    """The runs of lines that look like rows of a table, as first and last + 1."""
    blocks, index = [], 0
    while index < len(lines):
        if not _gaps(lines[index]):
            index += 1
            continue
        end = index + 1
        last_wide = index
        width = lines[index].right - lines[index].left
        while end < len(lines):
            step = lines[end].top - lines[end - 1].bottom
            near = step < 2.2 * lines[end].size or any(
                lines[end - 1].bottom - 2 <= rule <= lines[end].top + 2 for rule in rules
            )
            if not near:
                break
            if _gaps(lines[end]):
                last_wide = end
                width = max(width, lines[end].right - lines[end].left)
            elif lines[end].right - lines[end].left > 0.7 * width:
                break  # Text over the whole width, not in one of the columns.
            elif end - last_wide > 3:
                break
            end += 1
        block = lines[index : last_wide + 1]
        while len(block) > 1 and not _edges(block):
            block = block[:-1]
        if len(block) > 1 and _is_table(block):
            blocks.append((index, index + len(block)))
            index += len(block)
        else:
            index += 1
    return blocks


def _is_table(block: list[Line]) -> bool:
    """Whether lines with gaps at the same places are a table, and not text in columns."""
    edges = _edges(block)
    if not edges:
        return False
    rows = [
        [" ".join(word.text for word in cell) for cell in _cells(line, edges)] for line in block
    ]
    several = sum(sum(map(bool, row)) > 1 for row in rows)
    if several < 2 or several < 0.4 * len(rows):
        return False
    if len(edges) == 1 and all(_LABEL.fullmatch(row[0]) for row in rows if row[0]):
        return False  # Points of a list, with their numbers beside them.
    return not _is_columns(block, rows)


def _is_columns(block: list[Line], rows: list[list[str]]) -> bool:
    """Whether each part is running text of its own: long lines that nearly fill their column."""
    if len(block) < 4:
        return False
    for column in range(len(rows[0])):
        texts = [row[column] for row in rows if row[column]]
        if len(texts) < 0.5 * len(rows) or statistics.median(map(len, texts)) < 22:
            return False
    return True


def _continues(cells: list[str], above: list[str], numeric: set[int]) -> bool:
    """Whether a line only goes on with the text of the row above: it has no first cell."""
    filled = {column for column, text in enumerate(cells) if text}
    return (
        bool(filled)
        and 0 not in filled
        and not filled & numeric
        and all(above[column] for column in filled)
    )


def finish(table: Table) -> None:
    """Give a table without drawn cells its rows, once all lines of it are known."""
    from alysis_code.office.numeric_columns import is_number

    if not table.lines:
        return
    edges = _edges(table.lines)
    cells = [_cells(line, edges) for line in table.lines]
    texts = [[_cell_text(cell) if cell else "" for cell in row] for row in cells]
    numeric = {
        column
        for column in range(len(edges) + 1)
        if (found := [row[column] for row in texts if row[column]])
        and sum(map(is_number, found)) > len(found) / 2
    }
    rows: list[list[str]] = []
    held: list[list[Word]] = []  # The words of the last row, over all its lines.
    for row, words in zip(texts, cells, strict=True):
        if rows and _continues(row, rows[-1], numeric):
            held = [one + other for one, other in zip(held, words, strict=True)]
            rows[-1] = [_cell_text(cell) if cell else "" for cell in held]
        else:
            rows.append(row)
            held = words
    table.rows, table.lines = rows, []


# Paragraphs.


def _paragraphs(lines: list[Line], bullets: bool = True) -> list[Paragraph]:
    if not lines:
        return []
    # The edges of the text: a page number at the side of the page is not one.
    widest = max(line.right - line.left for line in lines)
    long = [line for line in lines if line.right - line.left >= 0.5 * widest]
    left, right = min(line.left for line in long), max(line.right for line in long)
    groups: list[list[Line]] = []
    for line in lines:
        if groups and _goes_on(groups[-1], line, right):
            groups[-1].append(line)
        else:
            groups.append([line])
    return [_paragraph(group, left, right, bullets) for group in groups]


def _first(line: Line) -> str:
    return line.words[0].text


def _is_item(line: Line) -> bool:
    first = _first(line)
    return (first[0] in _BULLETS or bool(_NUMBERED.fullmatch(first)) or first in "-–*o") and len(
        line.words
    ) > 1


def _goes_on(group: list[Line], line: Line, right: float) -> bool:
    last = group[-1]
    size = max(last.size, 1)
    if line.top - last.bottom > 0.75 * size or abs(line.size - last.size) > 0.12 * size:
        return False
    if _is_item(line):
        return False
    if len(group) > 1:
        usual = group[1].top - group[0].top
        if line.top - last.top > usual + 0.35 * size:
            return False
    if last.words[-1].style.bold != line.words[0].style.bold and (
        all(word.style.bold for word in last.words) or all(word.style.bold for word in line.words)
    ):
        return False
    from_right = has_right_to_left(line.text)
    if from_right:
        return True
    if len(group) > 1 and line.left - last.left > 0.9 * size and not _is_item(group[0]):
        return False
    # A line that had room for the next word was ended on purpose.
    return last.right + (line.words[0].right - line.words[0].left) + 0.3 * size > min(
        right, max(other.right for other in [*group, line]) + 2 * size
    )


def _before_next_line(text: str, following: str) -> str:
    """The end of a line as it reads before the next one: a word that was parted is one again."""
    ends_in_hyphen = re.search(rf"\w[-{_LINE_END}\u2010]$", text)
    if not ends_in_hyphen or not following[:1].isalnum():
        return text + " "
    return text[:-1] if following[0].islower() else text[:-1] + "-"


def _cell_text(words: list[Word]) -> str:
    """What stands in a cell, with a new line only where one was meant."""
    words = [replace(word) for word in words]
    for line in _lines(words):
        for word, after in itertools.pairwise(line.words):
            # Two amounts side by side are not one: 1 224 and 853 must not become 1 224 853.
            if (
                word.text[-1:].isdigit()
                and after.text[:1].isdigit()
                and after.left - word.right > 0.45 * word.style.size
            ):
                word.text += " "
    return "\n".join(paragraph.text for paragraph in _paragraphs(_lines(words), bullets=False))


def _paragraph(lines: list[Line], left: float, right: float, bullets: bool) -> Paragraph:
    runs: list[tuple[str, Style]] = []
    for line in lines:
        for index, (text, style) in enumerate(line.runs()):
            if not index and runs:
                runs[-1] = (_before_next_line(runs[-1][0], text), runs[-1][1])
            if runs and runs[-1][1] == style:
                runs[-1] = (runs[-1][0] + text, style)
            else:
                runs.append((text, style))
    runs = [(text.replace(_LINE_END, "-"), style) for text, style in runs]
    first = lines[0]
    bullet = bullets and first.words[0].text[0] in _BULLETS and len(runs[0][0]) + len(runs) > 2
    if bullet:
        text = runs[0][0][1:].lstrip()
        runs = [(text, runs[0][1]), *runs[1:]] if text else runs[1:]
    before, after = (
        min(line.left for line in lines) - left,
        right - max(line.right for line in lines),
    )
    size = first.size
    align = "left"
    if has_right_to_left("".join(text for text, _ in runs)):
        align = "start"
    elif before > 3 * size and abs(before - after) < 1.5 * size:
        align = "center"
    elif (
        before > 6 * size
        and after < 0.5 * size
        and all(abs(line.right - lines[0].right) < 1 for line in lines)
    ):
        align = "right"
    return Paragraph(
        runs,
        first.top,
        lines[-1].bottom,
        min(line.left for line in lines),
        max(line.right for line in lines),
        align,
        bullet,
        full=right - lines[-1].right < 2 * size,
    )


# The page as a whole.


def _flow(lines: list[Line], rules: list[float]) -> list:
    """A stretch of lines as paragraphs and tables."""
    items: list = []
    position = 0
    for begin, end in _aligned_blocks(lines, rules):
        items += _paragraphs(lines[position:begin])
        block = lines[begin:end]
        items.append(Table([], block[0].top, block[-1].bottom, lines=block))
        position = end
    return items + _paragraphs(lines[position:])


def _gutter(lines: list[Line]) -> tuple[int, int, float] | None:
    """Text in columns: the lines it takes, as first and last + 1, and where to part them."""
    places: Counter = Counter()
    for line in lines:
        for word, after in itertools.pairwise(line.words):
            if after.left - word.right > 0.8 * line.size:
                # A gap says nothing about where in it the columns part, so it counts for all of it.
                places.update(range(int(word.right) + 1, int(after.left) + 1, 2))
                places.update(range(int(word.right) + 2, int(after.left) + 1, 2))
    best = None
    for place, times in places.most_common(12):
        if times < 6:
            break
        begin = 0
        for end in range(len(lines) + 1):
            if end < len(lines) and not any(
                word.left < place < word.right for word in lines[end].words
            ):
                continue
            if _is_text_in_columns(lines[begin:end], place) and (
                best is None or end - begin > best[1] - best[0]
            ):
                best = begin, end, float(place)
            begin = end + 1
    return best


def _is_text_in_columns(lines: list[Line], place: float) -> bool:
    """Whether running text stands on both sides, and not the cells of a table."""
    if len(lines) < 6:
        return False
    for on_right in (False, True):
        parts = [
            Line(words)
            for line in lines
            if (words := [word for word in line.words if (word.left > place) == on_right])
        ]
        running = [
            part
            for part in parts
            if not _gaps(part) and sum(len(word.text) + 1 for word in part.words) > 25
        ]
        if len(running) < 5 or len(running) < 0.4 * len(parts):
            return False
        # Running text fills its lines: many of them end at the same place, or nearly.
        width = max(part.right for part in running) - min(part.left for part in running)
        if sum(part.right - part.left > 0.75 * width for part in running) < 0.5 * len(running):
            return False
    return True


def _within(drawn: _Drawn, left: float, top: float, right: float, bottom: float) -> _Drawn:
    """What is drawn in a part of the page."""

    def across(line) -> bool:
        return top <= line[0] < bottom and left <= (line[1] + line[2]) / 2 < right

    def down(line) -> bool:
        return left <= line[0] < right and top <= (line[1] + line[2]) / 2 < bottom

    def box(place) -> bool:
        return (
            left <= (place[0] + place[2]) / 2 < right and top <= (place[1] + place[3]) / 2 < bottom
        )

    return _Drawn(
        [line for line in drawn.across if across(line)],
        [line for line in drawn.down if down(line)],
        [place for place in drawn.shapes if box(place)],
        [place for place in drawn.images if box(place)],
    )


def _part(words: list[Word], drawn: _Drawn, depth: int = 0) -> list:
    """What a part of a page holds, in the order it is read. Columns are read one by one."""
    lines = _lines(words)
    found = _gutter(lines) if depth < 4 else None
    if found is None:
        return _one_column(words, drawn)
    begin, end, place = found
    far = 1e9
    top = (lines[begin - 1].bottom + lines[begin].top) / 2 if begin else -far
    bottom = (lines[end - 1].bottom + lines[end].top) / 2 if end < len(lines) else far
    middle = [word for line in lines[begin:end] for word in line.words]
    items: list = []
    for part, area in (
        ([word for line in lines[:begin] for word in line.words], (-far, -far, far, top)),
        ([word for word in middle if word.left <= place], (-far, top, place, bottom)),
        ([word for word in middle if word.left > place], (place, top, far, bottom)),
        ([word for line in lines[end:] for word in line.words], (-far, bottom, far, far)),
    ):
        items += _part(part, _within(drawn, *area), depth + 1)
    return items


def _one_column(words: list[Word], drawn: _Drawn) -> list:
    items: list = []
    tables = []
    for grid in _grids(drawn):
        if found := _ruled_table(grid, words):
            table, taken = found
            tables.append(table)
            gone = set(map(id, taken))
            words = [word for word in words if id(word) not in gone]
    figures = _figures(drawn.shapes, words, tables)
    for figure in figures:
        x0, y0, x1, y1 = figure.box
        words = [
            word
            for word in words
            if not (x0 <= (word.left + word.right) / 2 <= x1 and y0 <= word.middle <= y1)
        ]
    # What stands between two tables or pictures is read for itself.
    lines = _lines(words)
    rules = _merged(line[0] for line in drawn.across)
    position = 0
    for cut in sorted([*tables, *figures], key=lambda item: item.top):
        end = position
        while end < len(lines) and (lines[end].top + lines[end].bottom) / 2 < cut.top:
            end += 1
        items += [*_flow(lines[position:end], rules), cut]
        position = end
    items += _flow(lines[position:], rules)
    for box in drawn.images:
        index = next((at for at, item in enumerate(items) if item.top > box[1] - 2), len(items))
        items.insert(index, Picture(box))
    return items


def _is_unreadable(words: list[Word]) -> bool:
    """Whether the page's fonts don't say which letters they draw: a person sees a text, and what
    the file gives for it is noise."""
    kinds = Counter(unicodedata.category(char) for word in words for char in word.text)
    return kinds["Cc"] + kinds["Co"] + kinds["Cn"] > 0.2 * kinds.total()


def read_page(page, number: int) -> Page:
    """What a page holds, from top to bottom. Hold PDFIUM_LOCK in-process."""
    fonts: Counter = Counter()
    words, sideways = _words(page, fonts)
    width, height = page.get_size()
    if _is_unreadable(words):
        return Page(number, width, height, [], has_text=False)
    typed, notes = _added(page)
    words += typed
    drawn = _drawn(page)

    def is_shown(box) -> bool:
        wide, high = box[2] - box[0], box[3] - box[1]
        if words and wide * high > 0.7 * width * height:
            return False  # The scan that the words were read from, or a background.
        return wide * high > 60 and min(wide, high) > 6

    drawn.images = [box for box in drawn.images if is_shown(box)]
    items = _part(words, drawn)
    return Page(
        number,
        width,
        height,
        items,
        sideways=sideways,
        has_text=bool(words or sideways),
        drawings_left_out=bool(drawn.shapes)
        and not any(isinstance(item, Picture) and item.drawn for item in items),
        fonts=fonts,
        notes=notes,
    )


def _figures(shapes: list, words: list[Word], tables: list) -> list[Picture]:
    """Groups of drawn shapes that make up a figure, such as a chart, with the words in it."""
    boxes = [
        list(box)
        for box in shapes
        if not any(table.top - 2 <= box[1] and box[3] <= table.bottom + 2 for table in tables)
    ]
    if not 6 <= len(boxes) <= 5_000:
        return []
    groups: list[list] = []  # box and number of shapes
    for box in sorted(boxes, key=lambda box: box[1]):
        joined, count = box, 1
        rest = []
        for other, many in groups:
            if (
                other[0] - 12 <= joined[2]
                and joined[0] - 12 <= other[2]
                and other[1] - 12 <= joined[3]
                and joined[1] - 12 <= other[3]
            ):
                joined = [
                    min(other[0], joined[0]),
                    min(other[1], joined[1]),
                    max(other[2], joined[2]),
                    max(other[3], joined[3]),
                ]
                count += many
            else:
                rest.append((other, many))
        groups = [*rest, (joined, count)]
    figures = []
    for box, count in groups:
        inside = [
            word
            for word in words
            if box[0] <= (word.left + word.right) / 2 <= box[2] and box[1] <= word.middle <= box[3]
        ]
        running = sum(len(word.text) for word in inside)
        area = (box[2] - box[0]) * (box[3] - box[1])
        if count >= 6 and min(box[2] - box[0], box[3] - box[1]) > 40 and running * 200 < area:
            figures.append(Picture(tuple(box), drawn=True))
    return figures


# The document as a whole.


def join(pages: list[Page]) -> None:
    """Put together what goes on over the end of a page, and take off what stands on each one."""
    _take_off_edges(pages)
    _keep_logos_once(pages)
    before: Table | None = None
    for page in pages:
        first = page.items[0] if page.items else None
        goes_on = isinstance(first, Table) and before is not None and _same_table(before, first)
        if goes_on:
            _add_rows(before, first)
            before.pages.append(page.number)
            page.items.pop(0)
        for item in page.items:
            if isinstance(item, Table):
                item.pages = [page.number]
        if page.items or not goes_on:
            last = page.items[-1] if page.items else None
            before = last if isinstance(last, Table) else None
    for page in pages:
        for item in page.items:
            if isinstance(item, Table):
                finish(item)
                _drop_repeated_heading(item)
    _join_paragraphs(pages)
    _set_headings(pages)


def _add_rows(table: Table, more: Table) -> None:
    """Put the rows of the next page to a table."""
    if table.lines:
        table.lines += more.lines
        return
    begin = 1 if more.rows[0] == table.rows[0] and len(more.rows) > 1 else 0
    if _continues(more.rows[begin], table.rows[-1], set()):
        # The end of the page parted a row.
        table.rows[-1] = [
            "\n".join(filter(None, pair))
            for pair in zip(table.rows[-1], more.rows[begin], strict=True)
        ]
        begin += 1
    table.rows += more.rows[begin:]
    table.spans += more.spans[begin:]


def _same_table(one: Table, other: Table) -> bool:
    if bool(one.lines) != bool(other.lines):
        return False
    if one.lines:
        apart = len(_edges(one.lines)), len(_edges(other.lines))
        return len(_edges([*one.lines, *other.lines])) >= max(apart)
    return (
        len(one.rows[0]) == len(other.rows[0])
        and len(one.edges) == len(other.edges)
        and all(abs(a - b) < 4 for a, b in zip(one.edges, other.edges, strict=True))
    )


def _drop_repeated_heading(table: Table) -> None:
    from alysis_code.office.numeric_columns import number_columns

    if len(table.rows) < 2:
        return
    first = table.rows[0]
    numbers = (
        number_columns(table.rows[1:])
        if len(table.pages) == 1
        else number_columns(row for row in table.rows if row != first)
    )
    from alysis_code.office.numeric_columns import is_number

    table.heading = all(first) and not any(is_number(text) for text in first)
    if numbers and not any(is_number(first[column]) for column in numbers):
        table.heading = True
    if table.heading and len(table.pages) > 1:
        keep = [index for index, row in enumerate(table.rows) if not index or row != first]
        table.spans = [table.spans[index] for index in keep] if table.spans else []
        table.rows = [table.rows[index] for index in keep]


def _join_paragraphs(pages: list[Page]) -> None:
    last: Paragraph | None = None
    for page in pages:
        first = page.items[0] if page.items else None
        if (
            isinstance(last, Paragraph)
            and isinstance(first, Paragraph)
            and last.full
            and not first.bullet
            and first.text[:1].islower()
            and last.runs[-1][1].size == first.runs[0][1].size
        ):
            text, style = last.runs[-1]
            last.runs[-1] = (text + " ", style)
            last.runs += first.runs
            last.full = first.full
            page.items.pop(0)
        if page.items:
            last = page.items[-1]


def _set_headings(pages: list[Page]) -> None:
    usual = usual_size(pages)
    found = [
        item
        for page in pages
        for item in page.items
        if isinstance(item, Paragraph)
        and item.size >= 1.15 * usual
        and len(item.text) <= 200
        and not item.bullet
        and any(char.isalpha() for char in item.text)
    ]
    ranks = sorted({item.size for item in found}, reverse=True)
    for item in found:
        item.level = min(ranks.index(item.size), 3) + 1


def _keep_logos_once(pages: list[Page]) -> None:
    """A picture at the same place of most pages, such as a letterhead, stays on the first."""
    if len(pages) < 2:
        return
    places = Counter(
        tuple(round(side) for side in item.box)
        for page in pages
        for item in page.items
        if isinstance(item, Picture) and not item.drawn
    )
    seen = set()
    for page in pages:
        for item in [item for item in page.items if isinstance(item, Picture)]:
            place = tuple(round(side) for side in item.box)
            whole = (item.box[2] - item.box[0]) * (item.box[3] - item.box[1])
            if places[place] < max(2, 0.5 * len(pages)) or whole > 0.5 * page.width * page.height:
                continue
            if place in seen:
                page.items.remove(item)
            seen.add(place)


_COUNTED = (
    re.compile(
        r"(?P<before>.*?)(?<!\d)(?P<number>\d{1,4})(?P<between>\s*(?:/|[^\W\d]+)\s*)"
        r"(?P<total>\d{1,4})(?P<after>\W*)"
    ),
    re.compile(r"(?P<before>.*?)(?<!\d)(?P<number>\d{1,4})(?P<after>\W*)"),
    re.compile(r"(?P<before>)(?P<number>\d{1,4})(?P<after>\s+\D.*)"),
)


def _counted(text: str, page: int) -> list[tuple[Counted, int]]:
    """How a line can be read as wording around the page's number, with the count's start."""
    found = [pattern.fullmatch(text) for pattern in _COUNTED]
    return [
        (
            Counted(**{key: part for key, part in match.groupdict().items() if key != "number"}),
            int(match["number"]) - page,
        )
        for match in found
        if match
    ]


def _take_off_edges(pages: list[Page]) -> None:
    """Take out the lines that stand at the same place on most pages: headers and footers.

    What differs from page to page stays in the text, unless only the page's number does.
    """
    if len(pages) < 2:
        return
    usual = usual_size(pages)
    for at_top in (True, False):
        seen: Counter = Counter()
        found: list[tuple[Page, Paragraph, list[tuple]]] = []
        for page in pages:
            texts = [item for item in page.items if isinstance(item, Paragraph)]
            for item in texts[:3] if at_top else texts[-3:]:
                near = item.bottom < 0.12 * page.height if at_top else item.top > 0.88 * page.height
                if not near or len(item.text) > 200 or item.size > 1.15 * usual:
                    continue
                place = round((item.top if at_top else page.height - item.bottom) / 4)
                names = [
                    (place, item.text),
                    *((place, *reading) for reading in _counted(item.text, page.number)),
                ]
                found.append((page, item, names))
                seen.update(names)
        least = max(2, 0.5 * len(pages))
        for page, item, names in found:
            name = next((name for name in names if seen[name] >= least), None)
            if name is None:
                continue
            if name is not names[0]:
                item.counted = name[1]
            page.items.remove(item)
            (page.top_edge if at_top else page.bottom_edge).append(item)


def usual_size(pages: list[Page]) -> float:
    """The size most of the text has; 0 without any."""
    sizes: Counter = Counter()
    for page in pages:
        for item in page.items:
            for text, style in item.runs if isinstance(item, Paragraph) else ():
                sizes[style.size] += len(text)
    return sizes.most_common(1)[0][0] if sizes else 0.0
