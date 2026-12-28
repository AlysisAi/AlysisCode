"""What a Word, Excel or PowerPoint file held before a change and no longer holds.

A program that opens a file and saves it again writes only what it knows: a macro, a text box or a
tracked change can go without an error. Counting what stands in the file's parts, before and
after, shows it. Nothing is parsed, so a workbook with a million cells takes about a second, and
the names writers give their XML prefixes don't matter.
"""

from __future__ import annotations

import re
from io import BytesIO
from pathlib import PurePath
from typing import NamedTuple
from zipfile import BadZipFile, ZipFile

MAX_EXPANDED = 400 * 1024 * 1024
_FAMILIES = {
    **dict.fromkeys((".docx", ".docm", ".dotx", ".dotm"), "word"),
    **dict.fromkeys((".xlsx", ".xlsm", ".xltx", ".xltm"), "excel"),
    **dict.fromkeys((".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm"), "powerpoint"),
}


class _Kind(NamedTuple):
    name: str
    #: The parts it stands in.
    parts: re.Pattern[str]
    #: What is counted in them; without it, the parts themselves.
    marks: re.Pattern[bytes] | None = None
    #: Count how many different ones there are. Each writer tidies these up in its own way, so
    #: only a loss of more than half, of several, says something.
    different: bool = False


def _kind(name: str, parts: str, tags: str = "", mark: str = "", *, different=False) -> _Kind:
    if tags:
        mark = rf"<(?:[\w.-]+:)?(?:{tags})(?=[\s/>])"
    marks = re.compile(mark.encode()) if mark else None
    return _Kind(name, re.compile(parts, re.IGNORECASE), marks, different)


_EVERYWHERE = (
    _kind("macros", r".*/vbaProject\.bin"),
    _kind("embedded files", r"(?:word|xl|ppt)/embeddings/.+"),
    _kind("form controls", r".*/(?:activeX/activeX|ctrlProps/ctrlProp)\d*\.xml"),
    _kind("charts", r".*/charts/chart(?:Ex)?\d*\.xml"),
    _kind("diagrams (SmartArt)", r".*/diagrams/data\d*\.xml"),
    _kind("digital signatures", r"_xmlsignatures/.+\.xml"),
)
_WORD = r"word/(?:document|header\d*|footer\d*|footnotes|endnotes)\.xml"
_SHEET = r"xl/worksheets/[^/]+\.xml"
_DRAWING = r"xl/drawings/drawing\d*\.xml"
_SLIDE = r"ppt/slides/[^/]+\.xml"
_KINDS = {
    "word": (
        *_EVERYWHERE,
        _kind("tracked changes", _WORD, "ins|del|moveFrom|moveTo"),
        _kind("comments", r"word/comments\.xml", "comment"),
        _kind("footnotes and endnotes", _WORD, "footnoteReference|endnoteReference"),
        _kind("headers and footers", r"word/document\.xml", "headerReference|footerReference"),
        _kind("pictures", _WORD, "blip|imagedata"),
        _kind("text boxes", _WORD, "txbxContent"),
        _kind("tables", _WORD, "tbl"),
        _kind("links", _WORD, "hyperlink"),
        _kind("fields (such as page numbers or a table of contents)", _WORD, "fldSimple|instrText"),
        _kind("fill-in fields", _WORD, "sdt"),
        _kind("equations", _WORD, "oMath"),
        _kind(
            "text formatting",
            r"word/document\.xml",
            mark=r"<(?:[\w.-]+:)?rPr>(.{1,2000}?)</(?:[\w.-]+:)?rPr>",
            different=True,
        ),
    ),
    "excel": (
        *_EVERYWHERE,
        _kind("sheets", r"xl/workbook\.xml", "sheet"),
        # Rules and small charts in a file's extensions have an f of their own, with a prefix.
        _kind("formulas", _SHEET, mark=r"<(?:x:|ns\d+:)?f(?=[\s/>])"),
        _kind("pictures", _DRAWING, "pic"),
        _kind("text boxes and shapes", _DRAWING, "sp|cxnSp"),
        _kind("comments", r"xl/(?:comments/)?comments?\d*\.xml", "comment"),
        _kind("comment threads", r"xl/threadedComments/[^/]+\.xml", "threadedComment"),
        _kind(
            "text with its own formatting inside a cell",
            rf"xl/sharedStrings\.xml|{_SHEET}",
            "rPr",
        ),
        _kind("conditional formats", _SHEET, "cfRule"),
        _kind("input rules (data validation)", _SHEET, "dataValidation"),
        _kind("small charts in cells (sparklines)", _SHEET, "sparkline"),
        _kind("tables", r"xl/tables/table\d*\.xml"),
        _kind("pivot tables", r"xl/pivotTables/[^/]+\.xml"),
        _kind("slicers", r"xl/slicers/[^/]+\.xml", "slicer"),
        _kind(
            "names",
            r"xl/workbook\.xml",
            mark=r"<(?:[\w.-]+:)?definedName(?=\s)(?![^>]*_FilterDatabase)",
        ),
        _kind("links", _SHEET, "hyperlink"),
        _kind("links to other workbooks", r"xl/externalLinks/[^/]+\.xml"),
        _kind(
            "page headers and footers", _SHEET, mark=r"<(?:[\w.-]+:)?odd(?:Header|Footer)[^>]*>[^<]"
        ),
        _kind(
            "cell formatting",
            _SHEET,
            mark=r"<(?:[\w.-]+:)?c(?=\s)[^>]*?\ss=[\"'](\d+)",
            different=True,
        ),
    ),
    "powerpoint": (
        *_EVERYWHERE,
        _kind("slides", _SLIDE),
        _kind("pictures", _SLIDE, "pic"),
        _kind("videos and sounds", _SLIDE, "videoFile|audioFile"),
        _kind("tables", _SLIDE, "tbl"),
        _kind("speaker notes", r"ppt/notesSlides/[^/]+\.xml"),
        _kind("comments", r"ppt/comments/[^/]+\.xml", "cm"),
        _kind("animations", _SLIDE, "timing"),
        _kind("slide transitions", _SLIDE, "transition"),
        _kind("links", _SLIDE, "hlinkClick"),
    ),
}


class Lost(NamedTuple):
    what: str
    before: int
    after: int


def family(path: str | PurePath) -> str | None:
    """The kind of Office file a name stands for, or None."""
    return _FAMILIES.get(PurePath(path).suffix.lower())


def contents(data: bytes, of: str) -> dict[str, int] | None:
    """How many of each thing the file holds, or None if it isn't a file of that kind."""
    counts = dict.fromkeys((kind.name for kind in _KINDS[of]), 0)
    different: dict[str, set[bytes]] = {kind.name: set() for kind in _KINDS[of] if kind.different}
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = {entry.filename: entry for entry in archive.infolist()}
            if "[Content_Types].xml" not in entries:
                return None
            if sum(entry.file_size for entry in entries.values()) > MAX_EXPANDED:
                return None
            for name, entry in entries.items():
                found = [kind for kind in _KINDS[of] if kind.parts.fullmatch(name.lstrip("/"))]
                if not found:
                    continue
                part = archive.read(entry) if any(kind.marks for kind in found) else b""
                for kind in found:
                    if kind.different and kind.marks:
                        different[kind.name].update(m[1] for m in kind.marks.finditer(part))
                    elif kind.marks:
                        counts[kind.name] += sum(1 for _ in kind.marks.finditer(part))
                    else:
                        counts[kind.name] += 1
    except (BadZipFile, EOFError, NotImplementedError, OSError, RuntimeError, ValueError):
        return None
    return counts | {name: len(looks) for name, looks in different.items()}


def lost(before: dict[str, int], after: dict[str, int], of: str) -> list[Lost]:
    """What there is less of, in the order a person would miss it."""
    return [
        Lost(kind.name, had, has)
        for kind in _KINDS[of]
        if (had := before[kind.name]) > (has := after[kind.name])
        and (not kind.different or (had > 3 and has * 2 < had))
    ]
