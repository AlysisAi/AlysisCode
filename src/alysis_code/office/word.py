"""Bounded DOCX authoring and selected text edits, without a whole-package resave.

The command layer owns path authorization, staging, and atomic publication. This
adapter writes only its supplied, new output file after validating all edits.
Narrow package-preserving editing is adapted from the app's work-documents helper.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.enum.table import WD_TABLE_DIRECTION
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor, Twips
from docx.text.run import Run
from lxml import etree

from . import charts, word_structure
from .digests import require_digest
from .source_links import source_url
from .text_direction import right_to_left
from .word_links import HYPERLINK_REL, RUN_CHARACTERS, paragraph_sources

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS = {"w": W}
CHART_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
DOC_PART = "word/document.xml"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
MAX_SOURCE_BYTES = 50 * 1024 * 1024
MAX_UNPACKED = 100 * 1024 * 1024
MAX_PARAGRAPHS = 10_000
MAX_CHARACTERS = 1_000_000

GUIDE = {
    "format": "docx",
    "create": {
        "title": "Weekly brief",
        "blocks": [
            {"kind": "heading", "text": "Overview", "level": 1},
            {"kind": "paragraph", "text": "Draft text. Ελληνικό κείμενο."},
            {
                "kind": "paragraph",
                "runs": [
                    {"text": "Source: "},
                    {"text": "Decision record", "url": "https://example.invalid/decisions/1"},
                ],
            },
            {"kind": "table", "rows": [["Item", "Value"], ["Total", "10"]]},
        ],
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
            }
        ],
    },
    "add_or_remove": word_structure.GUIDE,
    "limits": [
        "Create: 1-200 blocks; heading levels 1-9; tables 1-200 rows and 1-8 columns; charts as in chart.",
        "The optional title is inserted as the first paragraph.",
        "Paragraphs and headings accept either text or 1-256 inline runs. Table cells accept a "
        "string or an object with runs. Each run has text and an optional absolute http, https "
        "or mailto URL. Use labels and URLs observed in the supplied material. Inspect lists "
        "each supported external source with its visible label.",
        "Inspect: main-body/table paragraphs only; headers, footers, notes and images are not extracted. Charts are listed with their kind, title and series.",
        "Edit: 1-100 changes: inline replacements, one per editable paragraph, each find occurring exactly once, and paragraphs or table rows to add or remove (add_or_remove).",
        "Edits require both source and paragraph SHA-256; unsupported complex selections fail.",
        "Replacement inherits formatting at the match start; pagination can change.",
        "DOCX only; no macros, embedded files other than chart data, active controls, signatures or external links other than hyperlinks.",
        "No docxtpl execution, renderer or visual approval in this adapter.",
    ],
}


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
    chart_data = _chart_workbooks(parts)
    for name, value in parts.items():
        if name in chart_data:
            # A chart's own data workbook (what Word's Edit Data opens), checked to be a
            # plain workbook; any other embedded file stays unsupported.
            problem = charts.chart_workbook_problem(value)
            if problem:
                raise ValueError(problem)
        elif any(
            marker in name.lower()
            for marker in ("vbaproject", "embeddings/", "activex/", "_xmlsignatures/")
        ):
            raise ValueError(
                "Macros, active controls, embedded files and signed DOCX packages are unsupported"
            )
        if name.lower().endswith((".xml", ".rels")):
            root = _xml(value)
            if name.lower().endswith(".rels"):
                for relation in root:
                    if relation.get("TargetMode", "").lower() == "external" and not relation.get(
                        "Type", ""
                    ).endswith("/hyperlink"):
                        raise ValueError("Linked external content is unsupported")
    content_types = _xml(parts["[Content_Types].xml"])
    if not any(
        item.get("PartName") == "/" + DOC_PART and item.get("ContentType") == MAIN_TYPE
        for item in content_types
    ):
        raise ValueError("Only standard, non-macro DOCX documents are supported")
    relations = _xml(parts["_rels/.rels"])
    main = [item for item in relations if item.get("Type", "").endswith("/officeDocument")]
    if len(main) != 1 or main[0].get("Target", "").lstrip("/") != DOC_PART:
        raise ValueError("Unsupported DOCX main document relationship")
    root = _xml(parts[DOC_PART])
    if root.tag != qn("w:document") or root.find(qn("w:body")) is None:
        raise ValueError("DOCX main part must contain a Word document body")
    return parts


def _chart_workbooks(parts: dict[str, bytes]) -> set[str]:
    """The .xlsx parts that chart parts hold their data in (their package relationships)."""
    types = {
        item.get("PartName", "").lstrip("/"): item.get("ContentType")
        for item in _xml(parts["[Content_Types].xml"])
        if item.tag.endswith("}Override")
    }
    result = set()
    for name, value in parts.items():
        folder, file = posixpath.split(name)
        if posixpath.basename(folder) != "_rels" or not file.endswith(".rels"):
            continue
        source = posixpath.join(posixpath.dirname(folder), file[: -len(".rels")])
        if types.get(source) != CHART_TYPE:
            continue
        for relation in _xml(value):
            target = relation.get("Target", "")
            if (
                relation.get("Type") == charts.PACKAGE_RELATIONSHIP
                and relation.get("TargetMode", "").lower() != "external"
                and target.lower().endswith(".xlsx")
            ):
                result.add(
                    target.lstrip("/")
                    if target.startswith("/")
                    else posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
                )
    return result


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


def _document_edit_restriction(parts: dict, root) -> str | None:
    if root.xpath(
        "//w:ins | //w:del | //w:moveFrom | //w:moveTo | //w:pPrChange | //w:rPrChange | //w:tblPrChange | //w:trPrChange | //w:tcPrChange | //w:sectPrChange | //w:altChunk",
        namespaces=NS,
    ):
        return "Tracked changes and imported content require a separate editing workflow"
    if "word/settings.xml" in parts:
        settings = _xml(parts["word/settings.xml"])
        for protection in settings.iter(qn("w:documentProtection")):
            if protection.get(qn("w:enforcement"), "0").lower() in ("1", "true", "on"):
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
    """The paragraph's text in order: each text element with what it holds, and what stands for a
    character (a tab, a line break) or a note without an element whose text could be changed."""
    _plain_ancestors(paragraph)
    nodes: list[tuple[object, str]] = []

    def read_run(run) -> None:
        for node in run:
            if node.tag in PROOFING_MARKS or node.tag == qn("w:rPr"):
                continue
            if node.tag == qn("w:t"):
                nodes.append((node, node.text or ""))
            elif node.tag in RUN_CHARACTERS:
                nodes.append((None, RUN_CHARACTERS[node.tag]))
            elif node.tag != qn("w:commentReference"):
                raise ValueError("Selected paragraph has non-text run content")

    for child in paragraph:
        if child.tag in PROOFING_MARKS or child.tag in _ANCHORS or child.tag == qn("w:pPr"):
            continue
        if child.tag == qn("w:r"):
            read_run(child)
        elif child.tag == qn("w:hyperlink") and all(run.tag == qn("w:r") for run in child):
            for run in child:
                read_run(run)
        else:
            raise ValueError("Selected paragraph has complex content")
    if "".join(text for _, text in nodes) != _paragraph_text(paragraph):
        raise ValueError("Selected paragraph has complex content")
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
    restriction = _document_edit_restriction(parts, root)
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
                "text_sha256": _digest(text.encode("utf-8")),
                "editable": reason is None,
                "edit_restriction": reason,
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


def _display_width(text: str) -> int:
    """How much of a line text takes: wide East Asian characters count twice, combining marks not at all."""
    return sum(
        0
        if unicodedata.combining(char)
        else 2
        if unicodedata.east_asian_width(char) in ("W", "F")
        else 1
        for char in text
    )


def _column_widths(rows: list[list[str]], total: int) -> list[int]:
    """Column widths (twips) that follow the content, as Word's AutoFit does.

    Each column keeps room for its longest word (up to 20 characters), short columns keep their
    text on one line, and the longest text takes the rest and wraps. A table whose text fits on one
    line per cell keeps its columns in proportion to that text. Measured in characters of the
    10.5 pt body text.
    """
    padding = 2.5  # the cell's left and right margins (0.08 inch each), in characters
    natural: list[float] = []
    minimum: list[float] = []
    for index in range(len(rows[0])):
        lines = [line for row in rows for line in (row[index].splitlines() or [""])]
        words = [word for line in lines for word in line.split()]
        natural.append(max([_display_width(line) for line in lines] + [1]) + padding)
        minimum.append(min(max([_display_width(word) for word in words] + [1]), 20) + padding)
    # An average character of the 10.5 pt body text is about 0.56 em wide: 117.6 twips.
    capacity = total / 117.6
    if sum(natural) <= capacity:
        weights = natural
    elif sum(minimum) >= capacity:
        weights = minimum
    else:
        # Short columns (numbers, dates, owners, checkboxes) keep their text on one line, shortest
        # first, while the columns after them can still have their longest word; the longest text
        # takes what is left and wraps.
        weights = list(minimum)
        spare = capacity - sum(minimum)
        order = sorted(range(len(natural)), key=lambda column: natural[column])
        for position, column in enumerate(order):
            share = spare / (len(order) - position)
            extra = min(natural[column] - minimum[column], share)
            weights[column] += extra
            spare -= extra
        weights[order[-1]] += spare
    widths = [int(total * weight / sum(weights)) for weight in weights]
    widths[-1] += total - sum(widths)
    return widths


def _fit_columns(table, rows: list[list[str]], total: int) -> None:
    """Fixed column widths from the content, written where Word and other readers both take them."""
    widths = _column_widths(rows, total)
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
    from docx.oxml import parse_xml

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
        _object(run, {"text", "url"}, "inline run")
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


def _write_runs(paragraph, runs: list[dict], *, bold: bool = False) -> None:
    for spec in runs:
        run = paragraph.add_run(spec["text"])
        if bold:
            run.bold = True
        if "url" in spec:
            link = OxmlElement("w:hyperlink")
            link.set(
                qn("r:id"), paragraph.part.relate_to(spec["url"], HYPERLINK_REL, is_external=True)
            )
            run.font.color.rgb = RGBColor.from_string("174A74")
            run.underline = True
            link.append(run._r)
            paragraph._p.append(link)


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


def add_table(document, texts: list[list[str]]):
    """Create an empty table with a repeating header and content-based widths."""
    section = document.sections[0]
    table = document.add_table(rows=len(texts), cols=len(texts[0]))
    table.style = "Table Grid"
    _fit_columns(
        table,
        texts,
        int((section.page_width - section.left_margin - section.right_margin) / 635),
    )
    table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    return table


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
        paragraph._p.get_or_add_pPr().append(OxmlElement("w:bidi"))
        for element in paragraph._p.iter(qn("w:r")):
            run = Run(element, paragraph)
            if right_to_left(run.text) is False and not any(map(right_to_left, run.text)):
                continue  # A name or address in a left-to-right script.
            run.font.rtl = True
            # Word gives right-to-left text its own bold and size settings.
            if run.font.bold:
                run.font.cs_bold = True

    for paragraph in document.paragraphs:
        mark(paragraph)
    for table in document.tables:
        cells = [paragraph for cell in table._cells for paragraph in cell.paragraphs]
        direction = bool(right_to_left("".join(paragraph.text for paragraph in cells)))
        if direction:
            table.table_direction = WD_TABLE_DIRECTION.RTL
        for paragraph in cells:
            mark(paragraph, direction)


def create(spec: dict, output: Path, workspace: Path) -> dict:
    """Create an editable, text-led DOCX at a new staged output path."""
    _spec(spec, {"title", "blocks"})
    title = _text(spec["title"], "title", limit=200) if "title" in spec else None
    blocks = spec.get("blocks")
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 200:
        raise ValueError("Provide between 1 and 200 content blocks")
    # Validate the entire specification before constructing potentially large tables.
    characters = len(title or "")
    paragraph_count = int(title is not None)
    chart_specs = {}
    table_texts = {}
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
            _object(
                block,
                {"kind", "text", "runs", "level"}
                if kind == "heading"
                else {"kind", "text", "runs"},
                "block",
            )
            if "runs" in block:
                if "text" in block:
                    raise ValueError("Provide either text or runs for a block")
                _, size = _validate_runs(block["runs"], limit=100_000, empty=kind == "paragraph")
                characters += size
            else:
                characters += len(_text(block.get("text"), "block text", empty=kind == "paragraph"))
            if kind == "heading" and (
                type(block.get("level", 1)) is not int or not 1 <= block.get("level", 1) <= 9
            ):
                raise ValueError("Heading level must be an integer from 1 through 9")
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
                        _object(cell, {"runs"}, "table cell")
                        text, size = _validate_runs(cell.get("runs"), limit=5000, empty=True)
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
    document = Document()
    document.core_properties.title = title or ""
    document.core_properties.author = ""
    document.core_properties.last_modified_by = ""
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)
    section.top_margin = section.bottom_margin = Inches(0.8)
    section.left_margin = section.right_margin = Inches(0.85)
    for name in ("Normal", "Title", *(f"Heading {i}" for i in range(1, 10))):
        document.styles[name].font.name = "Arial"
        fonts = document.styles[name].element.rPr.rFonts
        for theme_font in ("w:asciiTheme", "w:hAnsiTheme"):
            # A theme font takes precedence over the named one, and the theme's is Calibri.
            fonts.attrib.pop(qn(theme_font), None)
        document.styles[name].font.color.rgb = RGBColor(0, 0, 0)
    normal = document.styles["Normal"]
    normal.font.size = Pt(10.5)
    # Right-to-left text has its own size setting; left out, it would be 11 pt.
    complex_size = OxmlElement("w:szCs")
    complex_size.set(qn("w:val"), "21")
    normal.element.rPr.find(qn("w:sz")).addnext(complex_size)
    document.styles["Normal"].paragraph_format.space_after = Pt(8)
    if title:
        document.add_paragraph(title, "Title")
    for number, block in enumerate(blocks, 1):
        if block["kind"] == "chart":
            width = section.page_width - section.left_margin - section.right_margin
            height = section.page_height - section.top_margin - section.bottom_margin
            _add_chart(document, chart_specs[number], width, height)
        elif block["kind"] in ("heading", "paragraph"):
            style = f"Heading {block.get('level', 1)}" if block["kind"] == "heading" else None
            if "runs" in block:
                _write_runs(document.add_paragraph(style=style), block["runs"])
            else:
                document.add_paragraph(block["text"], style)
        else:
            rows = block["rows"]
            table = add_table(document, table_texts[number])
            for row_index, values in enumerate(rows):
                for cell, value in zip(table.rows[row_index].cells, values, strict=True):
                    if isinstance(value, dict):
                        _write_runs(cell.paragraphs[0], value["runs"], bold=row_index == 0)
                        continue
                    cell.text = value
                    if row_index == 0:
                        for run in cell.paragraphs[0].runs:
                            run.bold = True
    set_text_direction(document)
    stream = BytesIO()
    document.save(stream)
    data = stream.getvalue()
    result = _metadata(data)
    with output.open("xb") as staged:
        staged.write(data)
    return {**result, "operation": "create", "output_sha256": result["source_sha256"]}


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
    restriction = _document_edit_restriction(before, root)
    if restriction:
        raise ValueError(restriction)
    paragraphs = _paragraphs(root)
    edits = spec.get("edits")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 100:
        raise ValueError("Provide between 1 and 100 text edits")
    seen = set()
    changed = []
    expected_texts = {}
    link_targets = _link_targets(before)
    links_kept = []
    structure = []
    for selection in edits:
        action = next(
            (a for a in word_structure.ACTIONS if isinstance(selection, dict) and a in selection),
            None,
        )
        if action:
            extra = {"insert_row_after": {"cells"}, "remove": set(), "remove_row": set()}
            _object(
                selection,
                {action, "expected_text_sha256"} | extra.get(action, {"text", "like"}),
                "edit",
            )
            structure.append((action, selection))
            continue
        _object(selection, {"locator", "expected_text_sha256", "find", "replace"}, "edit")
        locator = _text(selection.get("locator"), "locator", limit=80)
        index = _paragraph_index(locator, len(paragraphs))
        if locator in seen:
            raise ValueError("Use one edit per paragraph in a revision")
        seen.add(locator)
        nodes = _text_nodes(paragraphs[index])
        original = "".join(text for _, text in nodes)
        _require_text(original, selection.get("expected_text_sha256"), locator)
        find = _text(selection.get("find"), "find")
        replacement = _text(selection.get("replace"), "replace", empty=True)
        if any(char in replacement for char in "\r\n\t"):
            raise ValueError("Edits support inline text replacements only")
        if original.count(find) != 1:
            raise ValueError("Find text must match exactly once in the selected paragraph")
        links = paragraph_sources(paragraphs[index], link_targets)[1]
        start = original.index(find)
        end = start + len(find)
        position = 0
        for node, value in nodes:
            next_position = position + len(value)
            if position < end and next_position > start:
                if node is None:
                    raise ValueError(
                        "The text to replace runs across a tab or line break; replace the text "
                        "on each side of it"
                    )
                prefix = value[: max(0, start - position)]
                suffix = value[max(0, end - position) :]
                insert = replacement if position <= start < next_position else ""
                node.text = prefix + insert + suffix
                node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            position = next_position
        links_kept += [
            {"locator": locator, "replaced": original[ref.start : ref.end], "url": ref.url}
            for ref in links
            if ref.start < end and start < ref.end
        ]
        changed.append(locator)
        expected_texts[locator] = original[:start] + replacement + original[end:]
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
            structure, paragraph_at, _inline_text, lambda: _paragraphs(root)
        )
    planned = _paragraphs(root)
    updated_xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    stream = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(stream, "w") as revised:
        revised.comment = original.comment
        for item in original.infolist():
            revised.writestr(
                item, updated_xml if item.filename == DOC_PART else before[item.filename]
            )
    result_data = stream.getvalue()
    after = _parts(result_data)
    if before.keys() != after.keys() or any(
        after[name] != value for name, value in before.items() if name != DOC_PART
    ):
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
        elif locator not in seen and etree.tostring(new) != old_xml[locator]:
            raise ValueError("Preservation failed: an unrelated paragraph changed")
        elif locator in seen and _paragraph_text(new) != expected_texts[locator]:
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
            **({"added_or_removed": structure_changes} if structure_changes else {}),
            "unchanged_package_parts": len(before) - 1,
            "package_parts_preserved": True,
            "unrelated_paragraphs_preserved": True,
            "replacement_formatting": "inherits the formatting at the match start",
            "pagination": "not_verified",
        },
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
