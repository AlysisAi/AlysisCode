"""The text of OpenDocument files, as LibreOffice and others save them."""

from __future__ import annotations

import zipfile
from collections.abc import Iterator

from ...bots.documents import PROTECTED, DocumentError, cell_text, clean

_NS = "urn:oasis:names:tc:opendocument:xmlns:"
_TEXT, _TABLE, _DRAW, _OFFICE, _PRESENTATION = (
    f"{{{_NS}{name}:1.0}}" for name in ("text", "table", "drawing", "office", "presentation")
)
_XLINK = "{http://www.w3.org/1999/xlink}"
# A sheet's empty end is stored as one row or cell repeated up to the last one a sheet can have.
_MOST_REPEATS = 1_000


def open_document_text(archive: zipfile.ZipFile) -> str:
    if b"encryption-data" in archive.read("META-INF/manifest.xml"):
        raise DocumentError(PROTECTED)
    from . import bounded

    body = _parsed(archive.read("content.xml")).find(f"{_OFFICE}body")
    blocks = _blocks(body)
    if body.find(f"{_OFFICE}text") is not None and "styles.xml" in archive.namelist():
        blocks = _with_margins(blocks, _parsed(archive.read("styles.xml")))
    return bounded(blocks).lstrip("\n")


def _parsed(data: bytes):
    from lxml import etree

    return etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True))


def _with_margins(blocks: Iterator[str], styles) -> Iterator[str]:
    yield from blocks
    lines = {}
    for part in styles.iter(*(f"{{{_NS}style:1.0}}{name}" for name in ("header", "footer"))):
        if text := cell_text("".join(_blocks(part))):
            lines[text] = None
    if lines:
        yield "\n--- Page headers and footers ---\n"
        yield from (f"{line}\n" for line in lines)


def _inline(element) -> str:
    """One paragraph's words, with tabs and line breaks, and its notes in place."""
    parts = [element.text or ""]
    for child in element:
        if child.tag == f"{_TEXT}page-number":
            pass  # an empty file shows "<number>" here
        elif child.tag == f"{_TEXT}s":
            parts.append(" " * min(int(child.get(f"{_TEXT}c", "1")), 100))
        elif child.tag == f"{_TEXT}tab":
            parts.append("\t")
        elif child.tag == f"{_TEXT}line-break":
            parts.append("\n")
        elif child.tag == f"{_TEXT}note":
            body = child.find(f"{_TEXT}note-body")
            parts.append(
                f" [note: {cell_text(''.join(_blocks(body)))}]" if body is not None else ""
            )
        elif child.tag == f"{_OFFICE}annotation":
            parts.append(f" [comment: {cell_text(''.join(_blocks(child)))}]")
        elif child.tag == f"{_TEXT}a":
            words, target = _inline(child), child.get(f"{_XLINK}href") or ""
            parts.append(f"{words} ({target})" if target and target != words else words)
        elif child.tag in (f"{_DRAW}frame", f"{_DRAW}custom-shape", f"{_DRAW}g"):
            parts.append(cell_text("".join(_blocks(child))))
        elif isinstance(child.tag, str):
            parts.append(_inline(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _repeats(element, name: str) -> int:
    return max(1, int(element.get(f"{_TABLE}{name}", "1")))


def _table(table) -> Iterator[str]:
    yield "\n"
    number = 0
    for row in table.iter(f"{_TABLE}table-row"):
        if next(row.iterancestors(f"{_TABLE}table"), None) is not table:
            continue
        cells = []
        for cell in row:
            if cell.tag not in (f"{_TABLE}table-cell", f"{_TABLE}covered-table-cell"):
                continue
            text = cell_text("".join(_blocks(cell)))
            times = _repeats(cell, "number-columns-repeated")
            cells += [text] * min(times, _MOST_REPEATS)
        line = "\t".join(cells).rstrip("\t")
        times = _repeats(row, "number-rows-repeated")
        for index in range(min(times, _MOST_REPEATS) if line else 0):
            yield f"Row {number + index + 1}: {line}\n"
        number += times
    yield "\n"


def _blocks(element) -> Iterator[str]:
    for child in element:
        if child.tag in (f"{_TEXT}p", f"{_TEXT}h"):
            if text := clean(_inline(child)).strip():
                level = (
                    int(child.get(f"{_TEXT}outline-level", "1")) if child.tag == f"{_TEXT}h" else 0
                )
                yield f"\n{'#' * level} {text}\n" if level else f"{text}\n"
        elif child.tag == f"{_TABLE}table":
            if name := child.get(f"{_TABLE}name"):
                yield f"--- {cell_text(name)} ---"
            yield from _table(child)
        elif child.tag == f"{_DRAW}page":
            yield f"\n--- Slide: {cell_text(child.get(f'{_DRAW}name'))} ---\n"
            yield from _blocks(child)
        elif child.tag == f"{_PRESENTATION}notes":
            if notes := cell_text("".join(_blocks(child))):
                yield f"Notes: {notes}\n"
        elif child.tag == f"{_TEXT}tracked-changes" or not isinstance(child.tag, str):
            continue  # text that was deleted from the document
        else:
            yield from _blocks(child)
