"""Bounded DOCX authoring and selected text edits, without a whole-package resave.

The command layer owns path authorization, staging, and atomic publication. This
adapter writes only its supplied, new output file after validating all edits.
Narrow package-preserving editing is adapted from the app's work-documents helper.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import unicodedata
from copy import deepcopy
from difflib import SequenceMatcher
from io import BytesIO
from itertools import accumulate, pairwise
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.enum.table import WD_TABLE_DIRECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor, Twips
from docx.text.paragraph import Paragraph
from docx.text.run import Run
from lxml import etree

from ..unicode_text import words_as_stored
from . import charts, text_format, word_leftovers, word_structure, word_tracking
from .column_widths import column_widths
from .digests import require_digest, shown_digest
from .everywhere import places_as_seen, whole_matches
from .numeric_columns import number_columns
from .pictures import image_bytes
from .source_links import source_url
from .text_direction import right_to_left
from .word_links import HYPERLINK_REL, paragraph_sources

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS = {"w": W}
CHART_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
DOC_PART = "word/document.xml"
MAIN_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    "application/vnd.ms-word.document.macroEnabled.main+xml",
}
MAX_SOURCE_BYTES = 50 * 1024 * 1024
MAX_UNPACKED = 100 * 1024 * 1024
MAX_PARAGRAPHS = 10_000
MAX_CHARACTERS = 1_000_000
MAX_EDITS = 500
MAX_PICTURES = 50

GUIDE = {
    "format": "docx",
    "create": {
        "title": "Weekly brief",
        "blocks": [
            {
                "kind": "heading",
                "text": "Overview",
                "level": 1,
                "format": {"font_color": "#1F4E79", "align": "center"},
            },
            {"kind": "paragraph", "text": "Draft text. Ελληνικό κείμενο."},
            {
                "kind": "paragraph",
                "runs": [
                    {"text": "Source: "},
                    {"text": "Decision record", "url": "https://example.invalid/decisions/1"},
                ],
            },
            {"kind": "list", "items": ["First point", {"text": "Part of it", "level": 2}]},
            {"kind": "list", "ordered": True, "items": ["First step", "Second step"]},
            {"kind": "table", "rows": [["Item", "Value"], ["Total", "10"]]},
        ],
    },
    "picture": {
        "block": {"kind": "image", "path": "assets/photo.jpg", "description": "Shop front"},
        "shape": "PNG or JPEG in the workspace. Optional width in inches; otherwise the picture's own "
        "size, at most the text width. description is the text for people who can't see it.",
    },
    "pages": {
        "header": "Optional top-level text at the top of every page.",
        "footer": "Optional top-level text at the bottom of every page.",
        "page_numbers": "true or false. Left out, a document of more than about a page gets them.",
        "page_break": {"kind": "page_break"},
    },
    "chart": {
        "block": {"kind": "chart", **charts.EXAMPLE},
        "shape": charts.SHAPE,
        "placement": "A chart block is a native Word chart at the full text width; its data "
        "is an embedded workbook that Word's Edit Data opens.",
    },
    "edit": {
        "expected_source_sha256": "Copy source_sha256 from inspect",
        "edits": [
            {
                "locator": "paragraph:2",
                "expected_text_sha256": "Copy this paragraph's text_sha256 from inspect",
                "find": "Overview",
                "replace": "Updated overview",
            },
            {
                "locator": "paragraph:4",
                "expected_text_sha256": "...",
                "text": "The whole paragraph in its new words, as for a translation",
            },
            {
                "locator": "paragraph:3",
                "expected_text_sha256": "...",
                "format": {"bold": True, "font_size": 14},
            },
            {"find": "Old name", "replace": "New name in every place"},
        ],
    },
    "add_or_remove": word_structure.GUIDE,
    "text_format": text_format.GUIDE
    + " Takes one: a paragraph, heading, run, table cell {text or runs, format}, a title "
    "{text, format}, and an edit. An edit with format changes the whole paragraph, or only the "
    "words of find, with or without replace; align always places the whole paragraph.",
    "limits": [
        "Create: 1-200 blocks; heading levels 1-9; tables 1-200 rows and 1-8 columns; lists 1-200 items; charts as in chart; pictures as in picture.",
        "The optional title is inserted as the first paragraph.",
        "Paragraphs and headings accept either text or 1-256 inline runs. Table cells accept a "
        "string or an object with text or runs. Each run has text and an optional absolute http, https "
        "or mailto URL. Use labels and URLs observed in the supplied material. Inspect lists "
        "each supported external source with its visible label.",
        "Inspect: main-body/table paragraphs only; headers, footers, notes and images are not extracted. Charts are listed with their kind, title and series.",
        f"Edit: 1-{MAX_EDITS} changes: inline replacements and formats, several for one paragraph where needed, each find occurring exactly once in it, or without a locator to change it in every place, text for a whole paragraph, and paragraphs or table rows to add or remove (add_or_remove).",
        "Edits require both source and paragraph SHA-256; unsupported complex selections fail.",
        "Replacement inherits formatting at the match start; pagination can change.",
        "Edit keeps macros (.docm), embedded files and links to other files as they are, and never runs or opens them. Where the document records its changes (Track Changes), each edit is recorded too. A signed or protected document can't be edited.",
        "No docxtpl execution, renderer or visual approval in this adapter.",
    ],
}


#: This many words that stay between two changed places make them two changes.
_WORDS_BETWEEN_CHANGES = 3
# What follows the direction in a paragraph's settings; Word's format has a fixed order.
_AFTER_DIRECTION = [
    f"w:{name}"
    for name in (
        "adjustRightInd snapToGrid spacing ind contextualSpacing mirrorIndents suppressOverlap jc "
        "textDirection textAlignment textboxTightWrap outlineLvl divId cnfStyle rPr sectPr "
        "pPrChange"
    ).split()
]


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _text(value: object, name: str, *, limit: int = 100_000, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or (not empty and not value.strip()):
        raise ValueError(f"{name} must be text with at most {limit} characters")
    if any(
        (ord(char) < 32 and char not in "\r\n\t")
        or 0xD800 <= ord(char) <= 0xDFFF
        or ord(char) in (0xFFFE, 0xFFFF)
        for char in value
    ):
        raise ValueError(f"{name} contains characters unsupported by document XML")
    return value


def _object(value: object, allowed: set[str], name: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    if value.keys() - allowed:
        raise ValueError(
            f"Unsupported {name} fields: {', '.join(sorted(value.keys() - allowed))}. "
            f"Allowed: {', '.join(sorted(allowed))}"
        )
    return value


def _spec(spec: dict, allowed: set[str]) -> None:
    _object(spec, allowed | {"schema_version"}, "specification")
    if "schema_version" in spec and (
        type(spec["schema_version"]) is not int or spec["schema_version"] != 1
    ):
        raise ValueError("Only schema_version 1 is supported")


def _xml(data: bytes):
    try:
        root = etree.fromstring(
            data,
            etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False),
        )
    except etree.XMLSyntaxError as error:
        raise ValueError("Invalid DOCX XML") from error
    # Checking the parsed declaration also covers UTF-16 XML encodings.
    if root.getroottree().docinfo.doctype:
        raise ValueError("DOCX XML document type declarations are unsupported")
    return root


def _read(source: Path) -> bytes:
    with source.open("rb") as stream:
        data = stream.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("DOCX source exceeds 50 MiB")
    return data


def _parts(data: bytes) -> dict[str, bytes]:
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > 2000 or sum(item.file_size for item in entries) > MAX_UNPACKED:
                raise ValueError("DOCX package exceeds expanded size limits")
            names = [item.filename for item in entries]
            if len(set(names)) != len(names):
                raise ValueError("Duplicate DOCX package entries")
            if any(
                "\\" in name or name.startswith("/") or ".." in name.split("/") for name in names
            ):
                raise ValueError("Invalid DOCX package entry path")
            if any(item.flag_bits & 1 for item in entries):
                raise ValueError("Encrypted DOCX packages are unsupported")
            parts = {item.filename: archive.read(item) for item in entries}
    except (BadZipFile, RuntimeError, NotImplementedError) as error:
        raise ValueError("File is not a readable DOCX package") from error
    if not {DOC_PART, "[Content_Types].xml", "_rels/.rels"}.issubset(parts):
        raise ValueError("Required DOCX package parts are missing")
    # Whatever else the package holds (macros, embedded files, links to other files) is neither
    # opened nor followed here, and an edit keeps it byte for byte.
    for name, value in parts.items():
        if name.lower().endswith((".xml", ".rels")):
            _xml(value)
    content_types = _xml(parts["[Content_Types].xml"])
    if not any(
        item.get("PartName") == "/" + DOC_PART and item.get("ContentType") in MAIN_TYPES
        for item in content_types
    ):
        raise ValueError("Only standard DOCX and DOCM documents are supported")
    relations = _xml(parts["_rels/.rels"])
    main = [item for item in relations if item.get("Type", "").endswith("/officeDocument")]
    if len(main) != 1 or main[0].get("Target", "").lstrip("/") != DOC_PART:
        raise ValueError("Unsupported DOCX main document relationship")
    root = _xml(parts[DOC_PART])
    if root.tag != qn("w:document") or root.find(qn("w:body")) is None:
        raise ValueError("DOCX main part must contain a Word document body")
    return parts


def _charts(parts: dict[str, bytes], root, paragraphs: list) -> list[dict]:
    """The charts in the main body: where they are, their kind, title and series."""
    targets = {}
    rels = parts.get("word/_rels/document.xml.rels")
    for relation in _xml(rels) if rels else ():
        if (
            relation.get("Type") == charts.CHART_RELATIONSHIP
            and relation.get("TargetMode", "").lower() != "external"
        ):
            target = relation.get("Target", "")
            targets[relation.get("Id")] = (
                target.lstrip("/")
                if target.startswith("/")
                else posixpath.normpath(posixpath.join("word", target))
            )
    found = []
    for element in root.xpath("/w:document/w:body//c:chart", namespaces={**NS, "c": charts.C}):
        part = targets.get(element.get(f"{{{charts.R}}}id"))
        if part not in parts or len(found) >= charts.MAX_CHARTS:
            continue
        paragraph = next(element.iterancestors(qn("w:p")), None)
        entry = {"locator": None, **charts.summarize(parts[part])}
        if paragraph is not None and paragraph in paragraphs:
            entry["locator"] = f"paragraph:{paragraphs.index(paragraph) + 1}"
        found.append(entry)
    return found


def _paragraphs(root) -> list:
    # Word saves a text box twice: as it is, and as a fallback for programs from before 2010.
    paragraphs = root.xpath(
        "/w:document/w:body//w:p[not(ancestor::mc:Fallback)]", namespaces={**NS, "mc": MC}
    )
    if len(paragraphs) > MAX_PARAGRAPHS:
        raise ValueError("DOCX exceeds 10000 main-body paragraphs")
    return paragraphs


def _paragraph_text(paragraph) -> str:
    return paragraph_sources(paragraph, {})[0]


def _settings(parts: dict):
    return _xml(parts["word/settings.xml"]) if "word/settings.xml" in parts else None


def _document_edit_restriction(parts: dict) -> str | None:
    if any(name.lower().startswith("_xmlsignatures/") for name in parts):
        return "The document is digitally signed; a change would void the signature"
    settings = _settings(parts)
    for protection in settings.iter(qn("w:documentProtection")) if settings is not None else ():
        if (
            protection.get(qn("w:enforcement"), "0").lower() in ("1", "true", "on")
            and protection.get(qn("w:edit")) != "trackedChanges"
        ):
            return "Document protection is enabled"
    return None


# Notes Word leaves for itself while a person works: where a spelling or grammar mark starts and
# ends, and where a page last broke. They hold no content, and Word makes them again.
PROOFING_MARKS = {qn("w:proofErr"), qn("w:lastRenderedPageBreak")}


def _require_text(original: str, digest: object, locator: str) -> None:
    require_digest(
        digest,
        _digest(original.encode("utf-8")),
        f"expected_text_sha256 of {locator}",
        f"Stale selection: {locator} differs from its expected_text_sha256",
    )


def _paragraph_index(locator: str, count: int) -> int:
    if not re.fullmatch(r"paragraph:[1-9][0-9]*", locator):
        raise ValueError("An edit must identify a one-based paragraph:N locator")
    index = int(locator[10:]) - 1
    if index >= count:
        raise ValueError("Selected paragraph is unavailable")
    return index


#: The parts of a file that an edit leaves alone although people read them, by their name.
_OTHER_TEXT = re.compile(r"word/(header|footer|footnotes|endnotes)\d*\.xml")


def _also_in(parts: dict, find: str) -> list[str]:
    """Where else the words stand: a name to change everywhere is often in the letterhead too."""
    return sorted(
        {
            place[1]
            for name, part in parts.items()
            if (place := _OTHER_TEXT.fullmatch(name))
            and any(
                whole_matches(_paragraph_text(paragraph), find)[0]
                for paragraph in _xml(part).iter(qn("w:p"))
            )
        }
    )


def _inline_text(value: object) -> str:
    text = _text(value, "text", empty=True)
    if any(char in text for char in "\r\n\t"):
        raise ValueError("Each new paragraph or cell takes one line of text; list the paragraphs")
    return text


def _plain_ancestors(paragraph) -> None:
    for ancestor in paragraph.iterancestors():
        if ancestor.tag not in {
            qn("w:document"),
            qn("w:body"),
            qn("w:tbl"),
            qn("w:tr"),
            qn("w:tc"),
        }:
            raise ValueError("Selected paragraph is inside unsupported complex content")


# Marks inside a paragraph that hold no text: the ends of bookmarks (every heading a table of
# contents lists has them) and of commented or restricted passages.
_ANCHORS = {
    qn(f"w:{name}")
    for name in (
        *("bookmarkStart", "bookmarkEnd", "commentRangeStart", "commentRangeEnd"),
        *("permStart", "permEnd"),
    )
}


def _text_nodes(paragraph) -> list[tuple[object, str]]:
    """The paragraph's text in order: each text element with what it holds. What an edit can't
    write into (a tab, a field, a picture, a note's mark, text somebody deleted) stands without
    an element, with the characters it shows, if any. An edit goes on either side of it."""
    _plain_ancestors(paragraph)
    nodes: list[tuple[object, str]] = []
    open_fields = 0

    def read_run(run) -> None:
        nonlocal open_fields
        for node in run:
            if node.tag in PROOFING_MARKS or node.tag in (qn("w:rPr"), qn("w:commentReference")):
                continue
            if node.tag == qn("w:t") and not open_fields:
                nodes.append((node, node.text or ""))
                continue
            if node.tag == qn("w:fldChar"):
                open_fields += {"begin": 1, "end": -1}.get(node.get(qn("w:fldCharType")), 0)
            nodes.append((None, _paragraph_text(node)))

    def read(parent) -> None:
        for child in parent:
            if child.tag in PROOFING_MARKS or child.tag in _ANCHORS or child.tag == qn("w:pPr"):
                continue
            if child.tag == qn("w:r"):
                read_run(child)
            elif child.tag in (qn("w:hyperlink"), qn("w:ins"), qn("w:moveTo")):
                read(child)
            else:
                nodes.append((None, _paragraph_text(child)))

    read(paragraph)
    if "".join(text for _, text in nodes) != _paragraph_text(paragraph):
        raise ValueError("Selected paragraph has complex content")
    if any(text for _, text in nodes) and not any(text for node, text in nodes if node is not None):
        raise ValueError(
            "Selected paragraph shows only what can't be written into, such as a field"
        )
    return nodes


def _link_targets(parts: dict) -> dict[str, str]:
    rels = parts.get("word/_rels/document.xml.rels")
    if not rels:
        return {}
    return {
        rel.get("Id"): rel.get("Target")
        for rel in _xml(rels)
        if rel.get("Type") == HYPERLINK_REL and rel.get("TargetMode") == "External"
    }


def _metadata(data: bytes, parts: dict | None = None) -> dict:
    parts = _parts(data) if parts is None else parts
    root = _xml(parts[DOC_PART])
    restriction = _document_edit_restriction(parts)
    targets = _link_targets(parts)
    records = []
    characters = 0
    url_characters = 0
    paragraphs = _paragraphs(root)
    places = word_structure.TablePlaces(paragraphs)
    for index, paragraph in enumerate(paragraphs, 1):
        text = _paragraph_text(paragraph)
        links = []
        if (
            next(paragraph.iter(qn("w:hyperlink"), qn("w:fldSimple"), qn("w:fldChar")), None)
            is not None
        ):
            visible, references = paragraph_sources(paragraph, targets)
            links = [{"text": visible[ref.start : ref.end], "url": ref.url} for ref in references]
            url_characters += sum(len(ref.url) for ref in references)
        characters += len(text)
        if characters + url_characters > MAX_CHARACTERS:
            raise ValueError("DOCX main-body text exceeds 1000000 characters")
        reason = restriction
        if reason is None:
            try:
                _text_nodes(paragraph)
            except ValueError as error:
                reason = str(error)
        records.append(
            {
                "locator": f"paragraph:{index}",
                "text": text,
                "text_sha256": shown_digest(_digest(text.encode("utf-8"))),
                "editable": reason is None,
                **(
                    {
                        "tracked_changes": "Holds changes nobody accepted yet; the text is as if they were"
                    }
                    if next(paragraph.iter(*word_tracking.MARKS), None) is not None
                    else {}
                ),
                **({"edit_restriction": reason} if reason else {}),
                **({"in_table": place} if (place := places.cell(paragraph)) else {}),
                **({"page_break": True} if word_structure.breaks_page(paragraph) else {}),
                **({"links": links} if links else {}),
            }
        )
    warnings = [
        "Extraction covers main-body and table text only; headers, footers, notes, images and layout are not verified.",
        "Page count and visual review require a separate renderer.",
    ]
    complex_content = root.xpath(
        "//w:drawing | //w:pict | //w:object | //w:altChunk | //w:del | //w:instrText | //w:fldSimple | //w:sym",
        namespaces=NS,
    )
    restricted_paragraphs = sum(not record["editable"] for record in records)
    if complex_content or restricted_paragraphs:
        warnings.append(
            "Complex main-body content is only partially extracted; field values are not recalculated."
        )
    if restriction:
        warnings.append(restriction)
    return {
        "format": "docx",
        "source_sha256": _digest(data),
        "paragraphs": records,
        "paragraph_count": len(records),
        "table_count": len(root.xpath("/w:document/w:body//w:tbl", namespaces=NS)),
        "charts": _charts(parts, root, paragraphs),
        "package_part_count": len(parts),
        "coverage": {
            "status": "partial"
            if complex_content or restriction or restricted_paragraphs
            else "complete_for_supported_content",
            "scope": "main-body/table paragraph text; excludes headers, footers, notes, images and layout",
            "characters": characters,
            "editable_paragraphs": len(records) - restricted_paragraphs,
        },
        "warnings": warnings,
        "visual_review": "not_performed",
    }


def inspect(source: Path) -> dict:
    """Inspect a bounded DOCX and return one-based, source-bound paragraph choices."""
    return _metadata(_read(source))


def _fit_columns(table, rows: list[list[str]], total: int) -> None:
    """Fixed column widths from the content, written where Word and other readers both take them."""
    # An average character of the 10.5 pt body text is about 0.56 em wide: 117.6 twips.
    widths = column_widths(rows, total, 117.6)
    table.autofit = False
    table_width = table._tbl.tblPr.find(qn("w:tblW"))
    if table_width is not None:
        table_width.set(qn("w:w"), str(total))
        table_width.set(qn("w:type"), "dxa")
    for column, width in zip(table._tbl.tblGrid.findall(qn("w:gridCol")), widths, strict=True):
        column.set(qn("w:w"), str(width))
    for row in table.rows:
        for cell, width in zip(row.cells, widths, strict=True):
            cell.width = Twips(width)


_INLINE_CHART = (
    '<w:drawing xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
    '<wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="0" cy="0"/>'
    '<wp:effectExtent l="0" t="0" r="0" b="0"/><wp:docPr id="1" name="Chart"/>'
    "<wp:cNvGraphicFramePr/><a:graphic>"
    '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
    '<c:chart r:id=""/></a:graphicData></a:graphic></wp:inline></w:drawing>'
)


def _chart_height(chart: charts.Chart, width: int, page_height: int) -> int:
    """A chart's height for its width: a 5:3 frame, taller for many horizontal bars."""
    height = width * 3 // 5
    if chart.chart == "bar":
        # About a third of an inch per category keeps horizontal bars and their labels legible.
        height = max(height, Inches(1.4) + Inches(0.3) * len(chart.categories))
    return int(min(height, page_height * 9 // 10))


def _add_chart(document, chart: charts.Chart, width: int, page_height: int) -> None:
    """A native Word chart in its own paragraph: a chart part, its data workbook, and an
    inline drawing that shows the chart at the full text width."""
    from docx.opc.constants import CONTENT_TYPE, RELATIONSHIP_TYPE
    from docx.opc.part import Part

    package = document.part.package
    chart_name = package.next_partname("/word/charts/chart%d.xml")
    workbook_name = package.next_partname("/word/embeddings/Microsoft_Excel_Sheet%d.xlsx")
    # A new part's first relationship is rId1; the chart XML cites its workbook by it.
    xml, workbook = charts.chart_part(chart, "rId1")
    chart_part = Part(chart_name, CONTENT_TYPE.DML_CHART, xml, package)
    data_part = Part(workbook_name, CONTENT_TYPE.SML_SHEET, workbook, package)
    if chart_part.relate_to(data_part, RELATIONSHIP_TYPE.PACKAGE) != "rId1":
        raise RuntimeError("The chart's data relationship was not its first")
    drawing = parse_xml(_INLINE_CHART)
    extent = drawing.find(".//" + qn("wp:extent"))
    extent.set("cx", str(int(width)))
    extent.set("cy", str(_chart_height(chart, int(width), int(page_height))))
    properties = drawing.find(".//" + qn("wp:docPr"))
    identifier = document.part.next_id
    properties.set("id", str(identifier))
    properties.set("name", f"Chart {identifier}")
    if chart.title:
        properties.set("descr", chart.title)
    drawing.find(".//" + qn("c:chart")).set(
        qn("r:id"), document.part.relate_to(chart_part, RELATIONSHIP_TYPE.CHART)
    )
    document.add_paragraph().add_run()._r.append(drawing)


def _validate_runs(runs: object, *, limit: int, empty: bool) -> tuple[str, int]:
    if not isinstance(runs, list) or not 1 <= len(runs) <= 256:
        raise ValueError("Provide 1-256 inline runs")
    labels = []
    characters = 0
    url_characters = 0
    for run in runs:
        _object(run, {"text", "url", "format"}, "inline run")
        if "format" in run:
            text_format.parse(run["format"], aligned=False)
        label = _text(run.get("text"), "run text", limit=limit, empty="url" not in run)
        characters += len(label)
        if characters > limit:
            raise ValueError(f"Inline text exceeds {limit} characters")
        labels.append(label)
        if "url" in run:
            url = source_url(run["url"])
            if url is None:
                raise ValueError("A source URL must be an absolute HTTP, HTTPS or mailto address")
            _text(url, "source URL")
            url_characters += len(url)
    text = "".join(labels)
    if not empty and not text.strip():
        raise ValueError("A heading must include visible text")
    return text, characters + url_characters


def link_run(paragraph, run, url: str) -> None:
    """Make the last run of a paragraph a link that looks like one."""
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), paragraph.part.relate_to(url, HYPERLINK_REL, is_external=True))
    run.font.color.rgb = RGBColor.from_string("174A74")
    run.underline = True
    link.append(run._r)
    paragraph._p.append(link)


def _content(value: dict, fields: set[str], name: str, *, limit: int, empty: bool):
    """The text and size of an object that holds text or runs, and may have a format."""
    _object(value, {"text", "runs", "format", *fields}, name)
    if "format" in value:
        text_format.parse(value["format"])
    if "runs" not in value:
        text = _text(value.get("text"), f"{name} text", limit=limit, empty=empty)
        return text, len(text)
    if "text" in value:
        raise ValueError(f"Provide either text or runs for a {name}")
    return _validate_runs(value["runs"], limit=limit, empty=empty)


def _format_run(run: Run, style: dict) -> None:
    font = run.font
    # Word keeps a second set of these for right-to-left and other complex scripts.
    if "bold" in style:
        font.bold = font.cs_bold = style["bold"]
    if "italic" in style:
        font.italic = font.cs_italic = style["italic"]
    if "underline" in style:
        font.underline = style["underline"]
    if "font_color" in style:
        font.color.rgb = RGBColor.from_string(style["font_color"][1:].upper())
    if "font_size" in style:
        font.size = Pt(style["font_size"])
        properties = run._r.rPr
        for size in properties.findall(qn("w:szCs")):
            properties.remove(size)
        size = OxmlElement("w:szCs")
        size.set(qn("w:val"), properties.find(qn("w:sz")).get(qn("w:val")))
        properties.find(qn("w:sz")).addnext(size)


def _place(properties, align: str) -> None:
    """Align a paragraph as seen on the page. Word's left is where the lines begin, which in a
    right-to-left paragraph is the right side."""
    bidi = properties.find(qn("w:bidi"))
    if bidi is not None and bidi.get(qn("w:val"), "1").lower() not in ("0", "false", "off"):
        align = {"left": "right", "right": "left"}.get(align, align)
    properties.jc_val = getattr(WD_ALIGN_PARAGRAPH, align.upper())


def _write_content(paragraph, value: str | dict, *, bold: bool = False) -> None:
    value = {"text": value} if isinstance(value, str) else value
    _write_runs(
        paragraph,
        value["runs"] if "runs" in value else [{"text": value["text"]}],
        bold=bold,
        style=value.get("format", {}),
    )


def _write_runs(paragraph, runs: list[dict], *, bold: bool = False, style: dict) -> None:
    if "align" in style:
        _place(paragraph._p.get_or_add_pPr(), style["align"])
    for spec in runs:
        run = paragraph.add_run(spec["text"])
        if bold:
            run.bold = True
        if "url" in spec:
            link_run(paragraph, run, spec["url"])
        _format_run(run, style | spec.get("format", {}))


def table_width(rows: list) -> int:
    """Check the supported table dimensions before constructing any Word cells."""
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= 200
        or not isinstance(rows[0], list)
        or not 1 <= len(rows[0]) <= 8
    ):
        raise ValueError("A table needs 1-200 rows and 1-8 columns")
    return len(rows[0])


def has_heading_row(table) -> bool:
    """Whether the first row of a table holds headings, as Word's own "Header Row" option says."""
    return not table._tbl.xpath("./w:tblPr/w:tblLook[@w:firstRow='0']")


def add_table(document, texts: list[list[str]], heading: bool = True):
    """Create an empty table with content-based widths, and a repeating header if it has one."""
    section = document.sections[0]
    table = document.add_table(rows=len(texts), cols=len(texts[0]))
    table.style = "Table Grid"
    _fit_columns(
        table,
        texts,
        int((section.page_width - section.left_margin - section.right_margin) / 635),
    )
    # Lines of text may stand close together in a document; the cells keep them off their borders.
    margins = OxmlElement("w:tblCellMar")
    for side in ("top", "bottom"):
        margin = OxmlElement(f"w:{side}")
        margin.set(qn("w:w"), "60")
        margin.set(qn("w:type"), "dxa")
        margins.append(margin)
    properties = table._tbl.tblPr
    # The order Word's format asks for: the margins come right before the table's look.
    look = properties.find(qn("w:tblLook"))
    if look is None:
        properties.append(margins)
    else:
        look.addprevious(margins)
    if heading:
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    elif look is not None:
        look.set(qn("w:firstRow"), "0")
    numbers = number_columns(texts[int(heading) :])
    for row in table.rows:
        for column, cell in enumerate(row.cells):
            # The cells have their own margins; space for the next paragraph would double the row.
            cell.paragraphs[0].paragraph_format.space_after = Pt(0)
            if column in numbers:
                cell.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.RIGHT
    for cell in table.rows[0].cells if heading else ():
        shade = OxmlElement("w:shd")
        shade.set(qn("w:val"), "clear")
        shade.set(qn("w:color"), "auto")
        shade.set(qn("w:fill"), "E7EEF3")
        cell._tc.get_or_add_tcPr().append(shade)
    return table


def add_rule(document) -> None:
    """A line across the page: an empty paragraph with a border under it."""
    border = OxmlElement("w:pBdr")
    line = OxmlElement("w:bottom")
    for name, value in (("val", "single"), ("sz", "6"), ("space", "1"), ("color", "auto")):
        line.set(qn(f"w:{name}"), value)
    border.append(line)
    document.add_paragraph()._p.get_or_add_pPr().append(border)


def hide_bullet(paragraph) -> None:
    """Leave out a list item's bullet, for an item that starts with a check box, and keep its place."""
    levels = {"List Bullet 2": 2, "List Bullet 3": 3}
    paragraph.paragraph_format.left_indent = Twips(360 * levels.get(paragraph.style.name, 1))
    paragraph.paragraph_format.first_line_indent = Twips(-360)
    paragraph._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0


def is_rule(paragraph) -> bool:
    properties = paragraph._p.pPr
    return (
        not paragraph.text
        and properties is not None
        and properties.find(f"{qn('w:pBdr')}/{qn('w:bottom')}") is not None
    )


def use_current_layout(document) -> None:
    """Lay the document out as Word does today. A file that doesn't name a version opens in
    "Compatibility Mode" of an earlier one, where a table stands out to the left of the text."""
    settings = document.settings.element
    compatibility = settings.find(qn("w:compat"))
    if compatibility is None:
        compatibility = OxmlElement("w:compat")
        later = (
            "docVars rsids mathPr attachedSchema themeFontLang clrSchemeMapping "
            "doNotIncludeSubdocsInStats doNotAutoCompressPictures forceUpgrade captions "
            "readModeInkLockDown smartTagType schemaLibrary shapeDefaults doNotEmbedSmartTags "
            "decimalSymbol listSeparator"
        ).split()
        after = next((item for item in settings if etree.QName(item).localname in later), None)
        settings.append(compatibility) if after is None else after.addprevious(compatibility)
    for mode in compatibility.findall(qn("w:compatSetting")):
        if mode.get(qn("w:name")) == "compatibilityMode":
            compatibility.remove(mode)
    mode = OxmlElement("w:compatSetting")
    for name, value in (
        ("name", "compatibilityMode"),
        ("uri", "http://schemas.microsoft.com/office/word"),
        ("val", "15"),
    ):
        mode.set(qn(f"w:{name}"), value)
    compatibility.append(mode)


def _leave_room_below_tables(document) -> None:
    """Word leaves no space between a table and what follows, and shows two tables as one."""
    for table in document.tables:
        below = table._tbl.getnext()
        if below.tag == qn("w:tbl"):
            between = OxmlElement("w:p")
            table._tbl.addnext(between)
            Paragraph(between, document).paragraph_format.space_after = Pt(0)
        elif below.tag == qn("w:p"):
            paragraph = Paragraph(below, document)
            if not paragraph.style.paragraph_format.space_before:  # headings have their own
                paragraph.paragraph_format.space_before = Pt(8)


def _add_list(document, items: list, ordered: bool) -> None:
    """A native list. Every ordered list, and every part of it under another step, starts at 1."""
    kind = "Number" if ordered else "Bullet"
    counters: dict[int, int] = {}
    for item in items:
        level = item.get("level", 1) if isinstance(item, dict) else 1
        style = document.styles[f"List {kind}" + (f" {level}" if level > 1 else "")]
        paragraph = document.add_paragraph(style=style)
        if ordered:
            counters = {depth: number for depth, number in counters.items() if depth <= level}
            if level not in counters:
                numbering = document.part.numbering_part.element
                own = numbering.num_having_numId(style.element.pPr.numPr.numId.val)
                number = numbering.add_num(own.abstractNumId.val)
                number.add_lvlOverride(ilvl=0).add_startOverride(1)
                counters[level] = number.numId
            paragraph._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = counters[
                level
            ]
        paragraph.paragraph_format.space_after = Pt(0)
        _write_content(paragraph, item)
    paragraph.paragraph_format.space_after = None


def _add_picture(document, picture: tuple[bytes, int, int], block: dict, width, height) -> None:
    data, pixels_wide, pixels_high = picture
    # A photo's own size at 96 dots per inch is far more than a page.
    wanted = Inches(block["width"]) if "width" in block else Inches(pixels_wide / 96)
    wanted = min(wanted, width, int(height * 0.9 * pixels_wide / pixels_high))
    paragraph = document.add_paragraph()
    shape = paragraph.add_run().add_picture(BytesIO(data), width=int(wanted))
    for side in "TBLR":
        # Left out, some readers put their own space around the picture and past the margin.
        shape._inline.set(f"dist{side}", "0")
    if description := block.get("description"):
        shape._inline.docPr.set("descr", description)


def _fills_pages(blocks: list, characters: int) -> bool:
    """Whether a new document takes more than about one page of 3,000 characters."""
    pages = characters / 3000
    for block in blocks:
        kind = block["kind"]
        if kind == "table":
            pages += len(block["rows"]) / 60
        elif kind in ("chart", "image"):
            pages += 0.4
        elif kind == "page_break":
            return True
        else:
            pages += (len(block["items"]) if kind == "list" else 1) / 80
    return pages > 1.1


def add_field(paragraph, code: str) -> list:
    """Write a field that Word counts itself, such as PAGE; returns its runs."""
    runs = []
    for kind, text in (
        ("begin", None),
        (None, code),
        ("separate", None),
        (None, None),
        ("end", None),
    ):
        run = paragraph.add_run("1" if kind is None and text is None else None)
        if kind:
            mark = OxmlElement("w:fldChar")
            mark.set(qn("w:fldCharType"), kind)
            run._r.append(mark)
        elif text:
            instruction = OxmlElement("w:instrText")
            instruction.text = text
            run._r.append(instruction)
        runs.append(run)
    return runs


def add_page_edges(document, header: str, footer: str, numbers: bool) -> None:
    section = document.sections[0]
    gray = RGBColor(0x59, 0x66, 0x73)

    def write(part, text: str, number: bool) -> None:
        paragraph = part.paragraphs[0]
        stops = paragraph.paragraph_format.tab_stops
        for stop in list(paragraph.style.paragraph_format.tab_stops):
            stops.add_tab_stop(stop.position, WD_TAB_ALIGNMENT.CLEAR)
        stops.add_tab_stop(
            section.page_width - section.left_margin - section.right_margin,
            WD_TAB_ALIGNMENT.RIGHT,
        )
        runs = [paragraph.add_run(text)] if text else []
        if number:
            if text:
                runs.append(paragraph.add_run("\t"))
            else:
                paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
            runs += add_field(paragraph, "PAGE")
        for run in runs:
            run.font.size = Pt(9)
            run.font.color.rgb = gray

    if header:
        write(section.header, header, False)
    if footer or numbers:
        write(section.footer, footer, numbers)


def set_text_direction(document) -> None:
    """Mark right-to-left paragraphs and tables of a new document, which Word does not infer.

    Without the marks their sentences are laid out from the left, with punctuation, brackets and
    words of another script in the wrong places.
    """

    def mark(paragraph, default: bool = False) -> None:
        text = _paragraph_text(paragraph._p)
        direction = right_to_left(text)
        if not (default if direction is None else direction):
            return
        properties = paragraph._p.get_or_add_pPr()
        align = properties.jc_val
        properties.insert_element_before(OxmlElement("w:bidi"), *_AFTER_DIRECTION)
        if align is not None:
            _place(properties, align.name.lower())
        for element in paragraph._p.iter(qn("w:r")):
            run = Run(element, paragraph)
            if right_to_left(run.text) is False and not any(map(right_to_left, run.text)):
                continue  # A name or address in a left-to-right script.
            run.font.rtl = True
            # Word gives right-to-left text its own bold and size settings.
            if run.font.bold:
                run.font.cs_bold = True
            if run.font.italic:
                run.font.cs_italic = True

    for paragraph in document.paragraphs:
        mark(paragraph)
    body = bool(right_to_left("".join(paragraph.text for paragraph in document.paragraphs)))
    for section in document.sections:
        for part in (section.header, section.footer):
            for paragraph in () if part.is_linked_to_previous else part.paragraphs:
                mark(paragraph, body)
    for table in document.tables:
        cells = [paragraph for cell in table._cells for paragraph in cell.paragraphs]
        direction = bool(right_to_left("".join(paragraph.text for paragraph in cells)))
        if direction:
            table.table_direction = WD_TABLE_DIRECTION.RTL
        for paragraph in cells:
            mark(paragraph, direction)


def use_a4(document) -> None:
    """The paper of every new Word file, as of the PDFs; the library's own is US Letter."""
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)


def new_document(title: str, font: str = "Arial", size: float = 10.5):
    """An empty document with Alysis's own look: its page, fonts and headings."""
    document = Document()
    document.core_properties.title = title
    document.core_properties.author = ""
    document.core_properties.last_modified_by = ""
    use_a4(document)
    section = document.sections[0]
    section.top_margin = section.bottom_margin = Inches(0.8)
    section.left_margin = section.right_margin = Inches(0.85)
    for name in ("Normal", "Title", *(f"Heading {i}" for i in range(1, 10))):
        document.styles[name].font.name = font
        fonts = document.styles[name].element.rPr.rFonts
        for theme_font in ("w:asciiTheme", "w:hAnsiTheme"):
            # A theme font takes precedence over the named one, and the theme's is Calibri.
            fonts.attrib.pop(qn(theme_font), None)
        document.styles[name].font.color.rgb = RGBColor(0, 0, 0)
        linked = document.styles[name].element.find(qn("w:link"))
        if linked is not None:
            # The same look for words of a line, which some readers also take for the whole line.
            character = next(
                item for item in document.styles if item.style_id == linked.get(qn("w:val"))
            )
            character.element.replace(
                character.element.rPr, deepcopy(document.styles[name].element.rPr)
            )
    normal = document.styles["Normal"]
    normal.font.size = Pt(size)
    # Right-to-left text has its own size setting; left out, it would be 11 pt.
    complex_size = OxmlElement("w:szCs")
    complex_size.set(qn("w:val"), str(round(size * 2)))
    normal.element.rPr.find(qn("w:sz")).addnext(complex_size)
    document.styles["Normal"].paragraph_format.space_after = Pt(8)
    return document


def create(spec: dict, output: Path, workspace: Path, *, read_guard=None) -> dict:
    """Create an editable, text-led DOCX at a new staged output path."""
    _spec(spec, {"title", "blocks", "header", "footer", "page_numbers"})
    header, footer = (
        _text(spec[name], name, limit=300) if name in spec else "" for name in ("header", "footer")
    )
    if any("\n" in text or "\t" in text for text in (header, footer)):
        raise ValueError("header and footer are one line of text each")
    if type(spec.get("page_numbers", True)) is not bool:
        raise ValueError("page_numbers must be true or false")
    title = spec.get("title")
    if isinstance(title, dict):
        title_text, _ = _content(title, set(), "title", limit=200, empty=False)
    else:
        title_text = _text(title, "title", limit=200) if "title" in spec else ""
    blocks = spec.get("blocks")
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 200:
        raise ValueError("Provide between 1 and 200 content blocks")
    # Validate the entire specification before constructing potentially large tables.
    characters = len(title_text)
    paragraph_count = int(bool(title))
    chart_specs = {}
    table_texts = {}
    pictures = {}
    for number, block in enumerate(blocks, 1):
        if not isinstance(block, dict):
            raise ValueError("Each content block must be an object")
        kind = block.get("kind")
        if kind == "chart":
            if len(chart_specs) >= charts.MAX_CHARTS:
                raise ValueError(f"A document can hold at most {charts.MAX_CHARTS} charts")
            chart = charts.parse(
                {key: value for key, value in block.items() if key != "kind"},
                f"Block {number} (chart)",
            )
            chart_specs[number] = chart
            characters += chart.text_length()
            paragraph_count += 1
        elif kind in ("paragraph", "heading"):
            paragraph_count += 1
            fields = {"kind", "level"} if kind == "heading" else {"kind"}
            _, size = _content(block, fields, "block", limit=100_000, empty=kind == "paragraph")
            characters += size
            if kind == "heading" and (
                type(block.get("level", 1)) is not int or not 1 <= block.get("level", 1) <= 9
            ):
                raise ValueError("Heading level must be an integer from 1 through 9")
        elif kind == "list":
            _object(block, {"kind", "items", "ordered"}, "list block")
            items = block.get("items")
            if not isinstance(items, list) or not 1 <= len(items) <= 200:
                raise ValueError("A list needs 1-200 items")
            if type(block.get("ordered", False)) is not bool:
                raise ValueError("ordered must be true or false")
            paragraph_count += len(items)
            for item in items:
                if isinstance(item, dict):
                    _, size = _content(item, {"level"}, "list item", limit=5000, empty=False)
                    if type(item.get("level", 1)) is not int or not 1 <= item.get("level", 1) <= 3:
                        raise ValueError("A list item's level must be 1, 2 or 3")
                else:
                    size = len(_text(item, "list item", limit=5000))
                characters += size
        elif kind == "image":
            _object(block, {"kind", "path", "width", "description"}, "image block")
            if "width" in block and (
                type(block["width"]) not in (int, float) or not 0.2 <= block["width"] <= 20
            ):
                raise ValueError("An image's width is in inches, 0.2 to 20")
            if "description" in block:
                _text(block["description"], "description", limit=2000)
            if len(pictures) >= MAX_PICTURES:
                raise ValueError(f"A document can hold at most {MAX_PICTURES} pictures")
            if read_guard is not None:
                read_guard(block.get("path"))
            pictures[number] = image_bytes(block.get("path"), workspace)
            if sum(len(data) for data, *_ in pictures.values()) > MAX_SOURCE_BYTES * 9 // 10:
                raise ValueError("The pictures are more than 45 MB together; make them smaller")
            paragraph_count += 1
        elif kind == "page_break":
            _object(block, {"kind"}, "page break block")
            paragraph_count += 1
        elif kind == "table":
            _object(block, {"kind", "rows"}, "table block")
            rows = block.get("rows")
            width = table_width(rows)
            paragraph_count += len(rows) * width
            table_texts[number] = []
            for row in rows:
                if not isinstance(row, list) or len(row) != width:
                    raise ValueError("All table rows must have the same column count")
                row_texts = []
                for cell in row:
                    if isinstance(cell, dict):
                        text, size = _content(cell, set(), "table cell", limit=5000, empty=True)
                    else:
                        text = _text(cell, "cell", limit=5000, empty=True)
                        size = len(text)
                    row_texts.append(text)
                    characters += size
                    if characters > MAX_CHARACTERS:
                        raise ValueError("DOCX creation text exceeds 1000000 characters")
                table_texts[number].append(row_texts)
        else:
            raise ValueError(f"Unsupported block kind: {kind}")
        if characters > MAX_CHARACTERS:
            raise ValueError("DOCX creation text exceeds 1000000 characters")
        if paragraph_count > MAX_PARAGRAPHS:
            raise ValueError("DOCX creation exceeds 10000 main-body paragraphs")
    document = new_document(title_text)
    section = document.sections[0]
    if title:
        _write_content(document.add_paragraph(style="Title"), title)
    for number, block in enumerate(blocks, 1):
        if block["kind"] == "chart":
            width = section.page_width - section.left_margin - section.right_margin
            height = section.page_height - section.top_margin - section.bottom_margin
            _add_chart(document, chart_specs[number], width, height)
        elif block["kind"] == "image":
            width = section.page_width - section.left_margin - section.right_margin
            height = section.page_height - section.top_margin - section.bottom_margin
            _add_picture(document, pictures[number], block, width, height)
        elif block["kind"] == "list":
            _add_list(document, block["items"], block.get("ordered", False))
        elif block["kind"] == "page_break":
            document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        elif block["kind"] in ("heading", "paragraph"):
            style = f"Heading {block.get('level', 1)}" if block["kind"] == "heading" else None
            _write_content(document.add_paragraph(style=style), block)
        else:
            rows = block["rows"]
            table = add_table(document, table_texts[number])
            for row_index, values in enumerate(rows):
                for cell, value in zip(table.rows[row_index].cells, values, strict=True):
                    _write_content(cell.paragraphs[0], value, bold=row_index == 0)
    _leave_room_below_tables(document)
    use_current_layout(document)
    add_page_edges(
        document, header, footer, spec.get("page_numbers", _fills_pages(blocks, characters))
    )
    set_text_direction(document)
    stream = BytesIO()
    document.save(stream)
    data = stream.getvalue()
    result = _metadata(data)
    with output.open("xb") as staged:
        staged.write(data)
    return {**result, "operation": "create", "output_sha256": result["source_sha256"]}


def _split_run(child) -> None:
    """Give a run's child and what follows it a run of their own with the same look."""
    run = child.getparent()
    rest = etree.Element(qn("w:r"), run.attrib)
    if (properties := run.find(qn("w:rPr"))) is not None:
        rest.append(deepcopy(properties))
    rest.extend([child, *child.itersiblings()])
    run.addnext(rest)


def _changed_words(old: str, new: str) -> list[tuple[int, int, str]]:
    """The stretches of the old text that change, each with its new words. Writing only these
    leaves the looks, links and notes in the rest alone, and records no more than what changed."""

    def words(text: str) -> list[str]:
        parts = [""]
        for char in text:
            # Letters, marks and digits make a word; anything else stands alone.
            joins = unicodedata.category(char)[0] in "LMN"
            if joins and unicodedata.category(parts[-1][-1:] or " ")[0] in "LMN":
                parts[-1] += char
            else:
                parts.append(char)
        return parts[1:]

    before, after = words(old), words(new)
    blocks = SequenceMatcher(None, before, after).get_matching_blocks()
    kept = [
        (a, b, size)
        for a, b, size in blocks
        # A few words alike in the middle of new ones are no reason to part the change in two.
        if not size
        or (a == 0 and b == 0)
        or (a + size == len(before) and b + size == len(after))
        or len("".join(before[a : a + size]).split()) >= _WORDS_BETWEEN_CHANGES
    ]
    changes = []
    old_at = new_at = 0
    for a, b, size in kept:
        if a > old_at or b > new_at:
            first, last, new_first, new_last = old_at, a, new_at, b
            if first == last:
                # Words are only added. They take the look of the word before them, or of the next.
                while first and not "".join(before[first:last]).strip():
                    first, new_first = first - 1, new_first - 1
                while last < len(before) and not "".join(before[first:last]).strip():
                    last, new_last = last + 1, new_last + 1
            changes.append((first, last, new_first, new_last))
        old_at, new_at = a + size, b + size
    places = [0, *accumulate(len(word) for word in before)]
    return [
        (places[first], places[last], "".join(after[new_first:new_last]))
        for first, last, new_first, new_last in changes
    ]


def _replace_text(paragraph, start: int, end: int, replacement: str, tracker=None) -> None:
    """Write other words in place of a stretch; they take the look of the stretch's beginning."""
    position = 0
    going = []
    for node, value in _text_nodes(paragraph):
        next_position = position + len(value)
        if position < end and next_position > start:
            if node is None:
                beside = _paragraph_text(paragraph)[:position][-40:]
                raise ValueError(
                    "The text to replace runs across a tab, line break, note, picture, field or a "
                    f"change that somebody recorded, right after {json.dumps(beside, ensure_ascii=False)}; "
                    "give one edit for the text on each side of it"
                )
            first, last = max(0, start - position), max(0, end - position)
            if tracker is None:
                insert = replacement if position <= start < next_position else ""
                node.text = value[:first] + insert + value[last:]
                node.set(word_structure.SPACE, "preserve")
            else:
                going.append(_run_of_its_own(node, value[:first], value[first:last], value[last:]))
        position = next_position
    if going:
        tracker.replaced(going, replacement)


def _run_of_its_own(node, before: str, text: str, after: str):
    """Part a text element in three, and give the middle one its own run, which is returned."""
    node.text = text
    node.set(word_structure.SPACE, "preserve")
    for other, place in ((before, node.addprevious), (after, node.addnext)):
        if other:
            piece = etree.Element(qn("w:t"))
            piece.text = other
            piece.set(word_structure.SPACE, "preserve")
            place(piece)
    if (following := node.getnext()) is not None:
        _split_run(following)
    if (previous := node.getprevious()) is not None and previous.tag != qn("w:rPr"):
        _split_run(node)
    return node.getparent()


def _format_text(
    paragraph, style: dict, start: int = 0, end: int | None = None, *, tracker=None
) -> None:
    """Change the look of a stretch of a paragraph's text, and of nothing beside it."""
    if "align" in style:
        old = paragraph.find(qn("w:pPr"))
        properties = _typed(old) if old is not None else OxmlElement("w:pPr")
        _place(properties, style["align"])
        if old is not None:
            paragraph.replace(old, properties)
        else:
            paragraph.insert(0, properties)
        if tracker is not None:
            tracker.look_changed(properties, old, "w:pPrChange")
    if not style.keys() - {"align"}:
        return
    nodes = _text_nodes(paragraph)
    if end is None:
        end = sum(len(value) for _, value in nodes)
    chosen = []
    before = None
    position = 0
    for node, value in nodes:
        first, last = max(start - position, 0), min(end - position, len(value))
        position += len(value)
        if node is None:
            continue
        # Up to three pieces: the text before the stretch, inside it and after it.
        texts = [(value[:first], False), (value[first:last], True), (value[last:], False)]
        if first >= last:
            texts = [(value, False)]
        for text, inside in [piece for piece in texts if piece[0]]:
            if node.text != text:
                rest = etree.Element(qn("w:t"))
                rest.text, node.text = node.text[len(text) :], text
                for piece in (node, rest):
                    piece.set(word_structure.SPACE, "preserve")
                node.addnext(rest)
            else:
                rest = None
            if before is not None and before[0] is node.getparent() and before[1] != inside:
                _split_run(node)
            before = (node.getparent(), inside)
            if inside:
                chosen.append(node)
            node = rest
    runs = list(dict.fromkeys(node.getparent() for node in chosen))
    if not runs:
        raise ValueError("This paragraph has no text to format; only align applies to it")
    for run in runs:
        typed = OxmlElement("w:r")
        old = run.find(qn("w:rPr"))
        if old is not None:
            typed.append(_typed(old))
            run.remove(old)
        _format_run(Run(typed, None), style)
        if typed.rPr is not None:
            if tracker is not None:
                tracker.look_changed(typed.rPr, old, "w:rPrChange")
            run.insert(0, typed.rPr)


def _typed(element):
    """The element as python-docx knows it, which keeps its children in Word's order."""
    return parse_xml(etree.tostring(element, with_tail=False))


def edit(source: Path, spec: dict, output: Path, workspace: Path) -> dict:
    """Apply guarded inline edits while retaining all other package-part bytes."""
    _spec(spec, {"expected_source_sha256", "edits"})
    data = _read(source)
    require_digest(
        spec.get("expected_source_sha256"),
        _digest(data),
        "expected_source_sha256",
        "Stale source: expected_source_sha256 must match the inspected DOCX",
    )
    before = _parts(data)
    root = _xml(before[DOC_PART])
    restriction = _document_edit_restriction(before)
    if restriction:
        raise ValueError(restriction)
    paragraphs = _paragraphs(root)
    tracker = word_tracking.Recorder(root) if word_tracking.recording(_settings(before)) else None
    edits = spec.get("edits")
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise ValueError(f"Provide between 1 and {MAX_EDITS} text edits")
    chosen: dict[str, tuple[int, str, list]] = {}
    link_targets = _link_targets(before)
    structure = []
    replaced = []
    for selection in edits:
        if isinstance(selection, dict) and "find" in selection and "locator" not in selection:
            _object(selection, {"find", "replace", "format"}, "edit without a locator")
            style = text_format.parse(selection["format"]) if "format" in selection else {}
            if not style and "replace" not in selection:
                raise ValueError("An edit needs replace, format or both")
            find = _text(selection["find"], "find")
            replacement = _inline_text(selection["replace"]) if "replace" in selection else None
            places, inside_words = [], 0
            for index, paragraph in enumerate(paragraphs):
                found, inside = whole_matches(_paragraph_text(paragraph), find)
                inside_words += inside
                if not found:
                    continue
                locator = f"paragraph:{index + 1}"
                try:
                    original = "".join(text for _, text in _text_nodes(paragraph))
                except ValueError as error:
                    raise ValueError(f"{locator} holds {find!r}: {error}") from error
                places.append(locator)
                stretches = chosen.setdefault(locator, (index, original, []))[2]
                for start in found:
                    end = start + len(find)
                    words = replacement and words_as_stored(find, original[start:end], replacement)
                    stretches.append((start, end, words, style, False))
            also = _also_in(before, find)
            if not places:
                raise ValueError(
                    f"{find!r} is nowhere in the main text"
                    + (" as words of its own, only inside longer ones" if inside_words else "")
                    + ". inspect with find shows how the document writes it."
                    + (f" It stands in: {', '.join(also)}, which can't be edited." if also else "")
                )
            replaced.append(
                {
                    "find": find,
                    "paragraphs": places,
                    **({"left_inside_longer_words": inside_words} if inside_words else {}),
                    **({"tell_the_person_it_still_stands_in": also} if also else {}),
                }
            )
            continue
        action = next(
            (a for a in word_structure.ACTIONS if isinstance(selection, dict) and a in selection),
            None,
        )
        if action:
            extra = {"insert_row_after": {"cells"}, "remove": {"with_contents"}}
            extra["remove_row"] = extra["remove"]
            _object(
                selection,
                {action, "expected_text_sha256"} | extra.get(action, {"text", "like", "format"}),
                "edit",
            )
            if "format" in selection:
                text_format.parse(selection["format"])
            structure.append((action, selection))
            continue
        _object(
            selection,
            {"locator", "expected_text_sha256", "find", "replace", "text", "format"},
            "edit",
        )
        if "text" in selection and selection.keys() & {"find", "replace"}:
            raise ValueError("Give text for the whole paragraph, or find and replace for a part")
        style = text_format.parse(selection["format"]) if "format" in selection else {}
        locator = _text(selection.get("locator"), "locator", limit=80)
        index = _paragraph_index(locator, len(paragraphs))
        if locator not in chosen:
            chosen[locator] = (
                index,
                "".join(text for _, text in _text_nodes(paragraphs[index])),
                [],
            )
        _, original, stretches = chosen[locator]
        _require_text(original, selection.get("expected_text_sha256"), locator)
        if style and not selection.keys() & {"find", "replace", "text"}:
            stretches.append((0, len(original), None, style, True))
            continue
        if "text" in selection:
            if not original:
                raise ValueError(f"{locator} is empty; add a paragraph after it instead")
            find, replacement = original, _text(selection["text"], "text")
        else:
            find = _text(selection.get("find"), "find")
            only_look = bool(style) and "replace" not in selection
            replacement = (
                None if only_look else _text(selection.get("replace"), "replace", empty=True)
            )
        if replacement is not None and any(char in replacement for char in "\r\n\t"):
            raise ValueError("Edits support inline text replacements only")
        found = places_as_seen(original, find)
        if len(found) != 1:
            raise ValueError("Find text must match exactly once in the selected paragraph")
        [start], end = found, found[0] + len(find)
        words = replacement and words_as_stored(find, original[start:end], replacement)
        stretches.append((start, end, words, style, False))
    changed = list(chosen)
    expected_texts = {}
    links_kept = []
    for locator, (index, original, stretches) in chosen.items():
        links = paragraph_sources(paragraphs[index], link_targets)[1]
        whole = [style for *_, style, is_whole in stretches if is_whole]
        if len(whole) > 1:
            raise ValueError(f"Give the format of the whole {locator} once")
        if whole:
            _format_text(paragraphs[index], whole[0], tracker=tracker)
        # Each find is in the text as it was read. From the end back, what one edit
        # changes doesn't move the place of the next.
        parts = sorted((part for part in stretches if not part[4]), key=lambda part: part[:2])
        for (_, end, *_), (start, *_) in pairwise(parts):
            if start < end:
                raise ValueError(
                    f"Two edits change the same words of {locator}; give one edit with the "
                    "final text"
                )
        text = original
        for start, end, replacement, style, _ in reversed(parts):
            if replacement is None:
                _format_text(paragraphs[index], style, start, end, tracker=tracker)
                continue
            for first, last, words in reversed(_changed_words(text[start:end], replacement)):
                _replace_text(paragraphs[index], start + first, start + last, words, tracker)
            if style and replacement:
                _format_text(
                    paragraphs[index], style, start, start + len(replacement), tracker=tracker
                )
            text = text[:start] + replacement + text[end:]
        links_kept += [
            {"locator": locator, "replaced": original[ref.start : ref.end], "url": ref.url}
            for ref in links
            if any(
                replacement is not None and ref.start < end and start < ref.end
                for start, end, replacement, *_ in parts
            )
        ]
        expected_texts[locator] = text
    structure_changes = []
    # What the saved document must hold: every paragraph that isn't new exactly as it was.
    kept = {id(paragraph): f"paragraph:{n}" for n, paragraph in enumerate(paragraphs, 1)}
    if structure:
        source_paragraphs = _paragraphs(_xml(before[DOC_PART]))

        def paragraph_at(locator: object, digest: object):
            index = _paragraph_index(_text(locator, "locator", limit=80), len(paragraphs))
            _plain_ancestors(paragraphs[index])
            original = _paragraph_text(source_paragraphs[index])
            if digest is not None:
                _require_text(original, digest, locator)
            return paragraphs[index]

        if any("expected_text_sha256" not in change for _, change in structure):
            raise ValueError("Each edit needs the paragraph's expected_text_sha256")
        structure_changes = word_structure.apply(
            structure, paragraph_at, _inline_text, lambda: _paragraphs(root), _format_text, tracker
        )
        if tracker is not None:
            # A removed paragraph stays in the file as deleted text.
            for paragraph in paragraphs:
                if word_structure.recorded_as_deleted(paragraph):
                    expected_texts[kept[id(paragraph)]] = ""
    planned = _paragraphs(root)
    updated_xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    updated = {**before, DOC_PART: updated_xml}
    if tracker is None and any(action in ("remove", "remove_row") for action, _ in structure):
        updated = word_leftovers.without_leftovers(before, DOC_PART, root, _xml)
    stream = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(stream, "w") as revised:
        revised.comment = original.comment
        for item in original.infolist():
            if item.filename in updated:
                revised.writestr(item, updated[item.filename])
    result_data = stream.getvalue()
    after = _parts(result_data)
    if after != updated:
        raise ValueError("Preservation failed: an unrelated package part changed")
    new_paragraphs = _paragraphs(_xml(after[DOC_PART]))
    if len(planned) != len(new_paragraphs):
        raise ValueError("Preservation failed: paragraph count changed")
    old_xml = {
        f"paragraph:{index}": etree.tostring(paragraph)
        for index, paragraph in enumerate(_paragraphs(_xml(before[DOC_PART])), 1)
    }
    for plan, new in zip(planned, new_paragraphs, strict=True):
        locator = kept.get(id(plan))
        if locator is None:
            if _paragraph_text(new) != _paragraph_text(plan):
                raise ValueError("Edit verification failed: a new paragraph's text differs")
        elif locator not in expected_texts and etree.tostring(new) != old_xml[locator]:
            raise ValueError("Preservation failed: an unrelated paragraph changed")
        elif locator in expected_texts and _paragraph_text(new) != expected_texts[locator]:
            raise ValueError(
                "Edit verification failed: resulting text differs from the requested edit"
            )
    result = _metadata(result_data, after)
    with output.open("xb") as staged:
        staged.write(result_data)
    return {
        **result,
        "operation": "edit",
        "input_sha256": _digest(data),
        "output_sha256": result["source_sha256"],
        "preservation": {
            "changed_paragraphs": changed,
            **({"replaced_everywhere": replaced} if replaced else {}),
            **({"added_or_removed": structure_changes} if structure_changes else {}),
            "unchanged_package_parts": sum(after.get(name) == before[name] for name in before),
            "package_parts_preserved": True,
            "unrelated_paragraphs_preserved": True,
            "replacement_formatting": "inherits the formatting at the match start, except for format",
            "pagination": "not_verified",
        },
        **(
            {
                "tracked_changes": "This document records its changes, so each of these is recorded "
                f"too, under the name {word_tracking.AUTHOR}. Tell the person: in Word they can "
                "accept or reject them."
            }
            if tracker is not None
            else {}
        ),
        **(
            {
                "link_addresses_unchanged": links_kept,
                "link_note": "Only the words of these links changed; each still opens the address "
                "shown. If the address should change too, this edit can't do it: tell the person.",
            }
            if links_kept
            else {}
        ),
    }
