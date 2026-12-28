"""The text of Word, Excel and PowerPoint files as Office saved them from 1997 to 2003.

Layouts: MS-DOC, MS-XLS and MS-PPT, as Microsoft publishes them.
"""

from __future__ import annotations

import re
import struct
from collections.abc import Iterator

from ...bots.documents import PROTECTED, DocumentError, cell_text, clean

PICTURES_NOT_READ = (
    "Pictures in this old kind of file can't be looked at here. Say so if they matter: saved again "
    "from Office in today's format, or as PDF, they can be."
)
_TOO_OLD = (
    "This file was saved by an Office older than 1997, so it can't be read here. Saved again from "
    "Office in today's format, or as PDF, it can be."
)


# ---------------------------------------------------------------- Word


def word_text(file) -> str:
    main = file.openstream("WordDocument").read()
    magic, version = struct.unpack_from("<HH", main)
    flags = struct.unpack_from("<H", main, 0x0A)[0]
    if flags & 0x0100:
        raise DocumentError(PROTECTED)
    if magic != 0xA5EC or version < 0xC1:
        raise DocumentError(_TOO_OLD)
    table = file.openstream("1Table" if flags & 0x0200 else "0Table").read()
    start, size = struct.unpack_from("<II", main, 0x01A2)
    text = _pieces(main, table[start : start + size])
    # The document's parts stand one after the other, each with its length in the header.
    parts, at = [], 0
    for offset, title in (
        (0x4C, ""),
        (0x50, "Footnotes"),
        (0x54, "Page headers and footers"),
        (0x58, None),
        (0x5C, "Comments"),
        (0x60, "Endnotes"),
        (0x64, "Text boxes"),
    ):
        (length,) = struct.unpack_from("<I", main, offset)
        words = _word_lines(text[at : at + length])
        at += length
        if words.strip() and title is not None:
            parts.append(f"\n--- {title} ---\n{words}" if title else words)
    return "".join(parts)


def _pieces(main: bytes, listing: bytes) -> str:
    """The text put together from its pieces: Word appends changes instead of moving text."""
    at = 0
    while at < len(listing) and listing[at] == 1:
        at += 3 + struct.unpack_from("<H", listing, at + 1)[0]
    if listing[at] != 2:
        raise ValueError("The document's list of pieces is damaged.")
    (size,) = struct.unpack_from("<I", listing, at + 1)
    pieces = listing[at + 5 : at + 5 + size]
    count = (size - 4) // 12
    places = struct.unpack_from(f"<{count + 1}I", pieces)
    parts = []
    for index in range(count):
        length = places[index + 1] - places[index]
        (where,) = struct.unpack_from("<I", pieces, 4 * (count + 1) + 8 * index + 2)
        if where & 0x40000000:
            start = (where & 0x3FFFFFFF) // 2
            parts.append(main[start : start + length].decode("cp1252", "replace"))
        else:
            # Counted in UTF-16 units: keep that count, also for a character that needs two.
            parts.append(main[where : where + 2 * length].decode("utf-16-le", "surrogatepass"))
    return "".join(parts)


def _word_lines(text: str) -> str:
    # A field holds its instruction, then what it shows. Of a link the address counts too.
    link = re.compile(r'\x13[^\x13-\x15]*?HYPERLINK\s+"([^"]*)"[^\x13-\x15]*\x14([^\x13\x15]*)\x15')
    text = link.sub(lambda m: m[2] if m[1] == m[2] else f"{m[2]} ({m[1]})", text)
    field = re.compile(r"\x13[^\x13-\x15]*(?:\x14([^\x13\x15]*))?\x15")
    while (shown := field.sub(lambda m: m[1] or "", text)) != text:
        text = shown
    text = text.replace("\x07\x07", "\n").replace("\x07", "\t")
    text = text.replace("\x1e", "-").replace("\x1f", "").replace("\x0c", "\n").replace("\r", "\n")
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return re.sub(r"\n{3,}", "\n\n", clean(text))


# ---------------------------------------------------------------- Excel


def workbook_blocks(data: bytes) -> Iterator[str]:
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True, logfile=_Silence())
    except xlrd.XLRDError as error:
        if "encrypt" in str(error).lower():
            raise DocumentError(PROTECTED) from None
        raise
    for number in range(book.nsheets):
        sheet = book.sheet_by_index(number)
        hidden = " (hidden)" if sheet.visibility else ""
        yield f"--- Sheet {number + 1} of {book.nsheets}: {cell_text(sheet.name)}{hidden} ---\n"
        empty = True
        for row in range(sheet.nrows):
            cells = (_cell(book, cell) for cell in sheet.row(row))
            if line := "\t".join(cells).rstrip("\t"):
                empty = False
                yield f"Row {row + 1}: {line}\n"
        yield "[This sheet is empty.]\n\n" if empty else "\n"
        book.unload_sheet(number)


class _Silence:
    def write(self, _text: str) -> None: ...


def _cell(book, cell) -> str:
    import xlrd

    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            moment = xlrd.xldate_as_datetime(cell.value, book.datemode)
        except (ValueError, OverflowError):
            return cell_text(cell.value)
        return cell_text(moment.time() if 0 <= cell.value < 1 else moment)
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return cell_text(bool(cell.value))
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(cell.value, "#ERROR")
    return cell_text(cell.value)


# ---------------------------------------------------------------- PowerPoint

_CHARS, _BYTES, _OUTLINE_REF = 0x0FA0, 0x0FA8, 0x0F9E
_SLIDE_LIST, _SLIDE_PLACE, _NOTES_ATOM = 0x0FF0, 0x03F3, 0x03F1
_EDIT, _PLACES = 0x0FF5, 0x1772


def _records(data: bytes, start: int, end: int) -> Iterator[tuple[int, int, int, int]]:
    """Every record between two places, those inside another one too: type, instance, start, end."""
    at = start
    while at + 8 <= end:
        head, kind, size = struct.unpack_from("<HHI", data, at)
        stop = min(end, at + 8 + size)
        yield kind, head >> 4, at + 8, stop
        at = at + 8 if head & 0xF == 0xF else stop


def _slide_words(data: bytes, kind: int, start: int, stop: int) -> str:
    raw = data[start:stop]
    if kind == _BYTES:
        return raw.decode("latin-1")
    return raw[: len(raw) // 2 * 2].decode("utf-16-le", "replace")


def slide_blocks(file) -> Iterator[str]:
    data = file.openstream("PowerPoint Document").read()
    user = file.openstream("Current User").read()
    token, edit = struct.unpack_from("<II", user, 12)
    if token == 0xF3D1C4DF:
        raise DocumentError(PROTECTED)
    # Saving appends what changed, so the newest place of each part is the one that counts.
    places: dict[int, int] = {}
    root, seen = None, set()
    while edit and edit not in seen:
        seen.add(edit)
        _slide, _version, edit, listing, document = struct.unpack_from("<IIIII", data, edit + 8)
        root = root or document
        at, end = listing + 8, listing + 8 + struct.unpack_from("<I", data, listing + 4)[0]
        while at + 4 <= end:
            (head,) = struct.unpack_from("<I", data, at)
            for index in range(head >> 20):
                at += 4
                places.setdefault((head & 0xFFFFF) + index, struct.unpack_from("<I", data, at)[0])
            at += 4

    def part(number: int) -> tuple[int, int]:
        start = places[number]
        return start + 8, start + 8 + struct.unpack_from("<I", data, start + 4)[0]

    slides: list[tuple[int, int, list[str]]] = []
    notes: dict[int, str] = {}
    for kind, which, start, stop in _records(data, *part(root)):
        if kind != _SLIDE_LIST or which not in (0, 2):
            continue
        for inner, _instance, begin, end in _records(data, start, stop):
            if inner == _SLIDE_PLACE:
                number, _flags, _texts, slide_id = struct.unpack_from("<IIiI", data, begin)
                if which == 0:
                    slides.append((number, slide_id, []))
                else:
                    owner, words = _notes(data, part(number))
                    notes[owner] = words
            elif which == 0 and slides and inner in (_CHARS, _BYTES):
                slides[-1][2].append(_slide_words(data, inner, begin, end))
    for index, (number, slide_id, outline) in enumerate(slides, 1):
        yield f"--- Slide {index} of {len(slides)} ---\n"
        said = [False] * len(outline)
        for kind, _instance, start, stop in _records(data, *part(number)):
            words = ""
            if kind in (_CHARS, _BYTES):
                words = _slide_words(data, kind, start, stop)
            elif kind == _OUTLINE_REF:
                (which,) = struct.unpack_from("<I", data, start)
                if which < len(outline) and not said[which]:
                    words, said[which] = outline[which], True
            if words := clean(words).strip():
                yield f"{words}\n"
        for words, done in zip(outline, said, strict=True):
            if not done and (words := clean(words).strip()):
                yield f"{words}\n"
        if notes.get(slide_id):
            yield f"Notes: {notes[slide_id]}\n"
        yield "\n"


def _notes(data: bytes, place: tuple[int, int]) -> tuple[int, str]:
    owner, words = 0, []
    for kind, _instance, start, stop in _records(data, *place):
        if kind == _NOTES_ATOM:
            (owner,) = struct.unpack_from("<I", data, start)
        elif kind in (_CHARS, _BYTES):
            words.append(cell_text(_slide_words(data, kind, start, stop)))
    return owner, " ".join(word for word in words if word and word != "*")
