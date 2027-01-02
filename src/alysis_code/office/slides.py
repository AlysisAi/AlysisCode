"""Bounded PPTX authoring and selective text and layout edits.

The common office command owns package/path validation and atomic publication. Output
paths here must be disposable staging paths. Edits copy the original package, replacing
only touched slide XML, so unrelated package members are not reserialized by python-pptx.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import unicodedata
from copy import deepcopy
from difflib import SequenceMatcher
from itertools import combinations
from pathlib import Path
from typing import NamedTuple
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from lxml import etree
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls, qn
from pptx.oxml.xmlchemy import OxmlElement
from pptx.text.text import _Paragraph
from pptx.util import Inches, Pt

from . import charts, mixed_looks, slide_notes, slide_structure, text_format
from .column_widths import column_widths
from .digests import require_digest, shown_digest
from .everywhere import places_to_write, whole_matches, written_over
from .numeric_columns import number_columns
from .pictures import image_bytes
from .slide_layout import preset_font_size
from .slide_links import annotated_frame, click_url, run_url, shape_url
from .slide_looks import Looks
from .source_links import source_url
from .text_direction import right_to_left

MAX_SLIDES = 50
# Decks people have are longer than the ones made here in one go.
MAX_EXISTING_SLIDES = 300
MAX_SHAPES = 100
MAX_OVERLAP_EXAMPLES = 20
MAX_TEXT = 20_000
MAX_TOTAL_TEXT = 200_000
EMU_PER_INCH = 914400


class _TextBounds(NamedTuple):
    shape_id: int
    left: int
    top: int
    right: int
    bottom: int


TEXT_EDITING = (
    "To add, remove or change lines of a text, such as the points of a list, give text as the list "
    "of all its lines with the text_sha256 of the whole text: lines that stay the same keep their "
    "formatting, and a new one gets that of the line it stands at. whole_text_editable says whether "
    "every line can change this way. A line with several runs (bold words, links) or a field changes "
    "only by its paragraph and run. People can edit this native text directly in PowerPoint."
)


GUIDE = {
    "format": "pptx",
    "create": {
        "title": "Quarterly review",
        "slides": [
            {
                "title": "Επισκόπηση",
                "body": [
                    "First point",
                    {
                        "runs": [
                            {"text": "Source: "},
                            {"text": "Decision record", "url": "https://example.invalid/records/1"},
                        ]
                    },
                ],
                "speaker_notes": "What to say on this slide",
            }
        ],
    },
    "elements": [
        {
            "type": "text",
            "text": "Text",
            "x": 0.6,
            "y": 1.5,
            "width": 5,
            "height": 2,
            "format": {"font_size": 24, "font_color": "#C00000", "align": "center"},
        },
        {
            "type": "table",
            "rows": [["Region", "Sales"], ["Athens", "42"]],
            "x": 0.6,
            "y": 4,
            "width": 6,
            "height": 2,
        },
        {"type": "image", "path": "assets/photo.png", "x": 7, "y": 1.5, "width": 5, "height": 4},
        {"type": "chart", **charts.EXAMPLE, "x": 0.6, "y": 1.5, "width": 8, "height": 5},
    ],
    "chart": charts.SHAPE + " On a slide a chart element also takes x, y, width and height.",
    "edit": {
        "expected_source_sha256": "Use source_sha256 from inspect",
        "edits": [
            {
                "slide": 1,
                "shape_id": 2,
                "expected_text_sha256": "Use text_sha256 from inspect",
                "text": "Revised title",
            },
            {
                "slide": 1,
                "shape_id": 3,
                "bounds": {"x": 1, "y": 2, "width": 6, "height": 2},
            },
            {"slide": 1, "speaker_notes": "What to say on this slide"},
            {"find": "Old name", "replace": "New name on every slide and in all notes"},
            {
                "slide": 2,
                "shape_id": 2,
                "expected_text_sha256": "...",
                "format": {"bold": True, "font_color": "#1F4E79"},
            },
        ],
    },
    "add_move_or_remove_slides": slide_structure.GUIDE,
    "locators": "slide, paragraph, run, row and column are 1-based; shape_id is the PPTX shape ID. Include both paragraph and run for precise run edits. Several runs of one shape can be changed together, one edit for each run. Include both row and column for a table cell.",
    "text_editing": TEXT_EDITING,
    "speaker_notes": "Plain text the audience does not see, one paragraph per line. In an edit it "
    "replaces all notes of that slide; an empty text removes them. Inspect returns saved notes.",
    "text_format": text_format.GUIDE
    + " Takes one: a title, body paragraph or table cell as {text or runs, format}, a run, a "
    "positioned text element, and an edit, with or without text.",
    "source_links": "Use short clickable labels for observed sources. Titles, body paragraphs and "
    "table cells accept a string or {runs: [{text, url?}, ...]}. A positioned text element accepts text, "
    "runs or paragraphs. Each url is an absolute http, https or mailto address. Inspect returns "
    "saved run and shape URLs. Put references in a short row when a slide has several sources.",
    "preset_layout": "Give each slide its title in title, not as a positioned text: PowerPoint's outline and screen readers go by it. Two or more body paragraphs become points with bullets; don't type bullets "
    "into the text. Slides from the second on show their number at the bottom right. The built-in title and body select a readable font size for the available "
    "space. A body that will not fit at 16 pt should be shortened, split across slides or arranged "
    "with positioned elements. Positioned text keeps its requested font size. Render to verify fit.",
    "limits": {
        "slides": MAX_SLIDES,
        "slides_of_an_existing_deck": MAX_EXISTING_SLIDES,
        "shapes_per_slide": MAX_SHAPES,
        "characters_per_text": MAX_TEXT,
        "characters_total": MAX_TOTAL_TEXT,
        "table_rows": 20,
        "table_columns": 10,
        "inspection": "At most 5000 table cells, 20000 paragraph/run nodes, 8 group levels; imported tables at most 100 rows and 100 columns.",
        "images": "Local workspace PNG/JPEG only, <=20 MiB, <=25 million pixels; contain-fit preserves aspect ratio.",
        "editing": "Text, layout, speaker notes, and adding, removing or moving slides. A line with several runs requires a paragraph/run locator. Grouped shapes, fields, merged cells and non-text shapes cannot be edited. The macros of a .pptm stay as they are and never run.",
        "layout": "New decks use a 16:9 slide. Positions and sizes use inches. Inspect reports intersecting text boxes for visual review. To move or resize an unrotated, top-level text box, edit its bounds on the inspected file. The text and formatting are preserved. Review the rendered page after a layout edit.",
    },
}


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _keys(value: object, allowed: set[str], label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    unknown = value.keys() - allowed
    if unknown:
        raise ValueError(
            f"Unsupported {label} fields: {', '.join(sorted(map(str, unknown)))}. "
            f"Allowed: {', '.join(sorted(allowed))}"
        )
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise ValueError(f"{label} must be text with at most {MAX_TEXT} characters")
    if any(unicodedata.category(c) == "Cs" or (ord(c) < 32 and c not in "\n\t") for c in value):
        raise ValueError(f"{label} contains unsupported control characters")
    return value


def _number(value: object, label: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    if not low <= value <= high:
        raise ValueError(f"{label} must be between {low} and {high}")
    return float(value)


def _integer(value: object, label: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{label} must be an integer between {low} and {high}")
    return value


def _bool(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} must be boolean")
    return value


def _bounds(element: dict, slide_width: int, slide_height: int) -> tuple[int, ...]:
    values = tuple(
        Inches(_number(element.get(k), k, 0 if k in ("x", "y") else 0.1, 56))
        for k in ("x", "y", "width", "height")
    )
    x, y, width, height = values
    if x + width > slide_width or y + height > slide_height:
        raise ValueError("Shape bounds extend outside the slide")
    return values


def _check_text_frame(width: int, height: int) -> None:
    """Validate usable geometry; only rendering can determine text layout."""
    width_pt = width / EMU_PER_INCH * 72 - 14.4
    height_pt = height / EMU_PER_INCH * 72 - 7.2
    if width_pt <= 0 or height_pt <= 0:
        raise ValueError("Text frame is too small")
    # Character counts cannot model fonts, shaping or line breaking. Preserve
    # the supplied text and report layout as unchecked until page review.


class _Piece(NamedTuple):
    """Text of one look inside a paragraph; align is the whole paragraph's."""

    text: str
    url: str | None
    style: dict


def _text_content(values: list, label: str) -> tuple[list[list[_Piece]], int]:
    """One editable paragraph per source line, with links attached to their own labels."""
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("Provide at most 100 text paragraphs")
    paragraphs = []
    characters = max(0, len(values) - 1)
    for value in values:
        style = {}
        if isinstance(value, dict):
            _keys(value, {"text", "runs", "format"}, label)
            if ("text" in value) == ("runs" in value):
                raise ValueError(f"A {label} requires one of text or runs")
            if "format" in value:
                style = text_format.parse(value["format"])
            runs = value["runs"] if "runs" in value else [{"text": value["text"]}]
            if not isinstance(runs, list) or not 1 <= len(runs) <= 256:
                raise ValueError("Provide 1-256 inline runs")
        else:
            runs = [{"text": value}]
        current = []
        for run in runs:
            _keys(run, {"text", "url", "format"}, "inline run")
            look = style
            if "format" in run:
                look = style | text_format.parse(run["format"], aligned=False)
            text = _text(run.get("text"), label)
            url = None
            if "url" in run:
                url = source_url(run["url"])
                if not url or not text.strip():
                    raise ValueError(
                        "A source URL needs a visible label and an absolute HTTP, HTTPS or mailto address"
                    )
            for index, part in enumerate(text.split("\n")):
                if index:
                    paragraphs.append(current)
                    current = []
                current.append(_Piece(part, url, look))
                characters += len(part) + len(url or "") + int(index > 0)
                if characters > MAX_TEXT:
                    raise ValueError(
                        f"{label} must be text with at most {MAX_TEXT} characters including source URLs"
                    )
        paragraphs.append(current)
    return paragraphs, characters


def _write_text(
    frame,
    paragraphs: list[list[_Piece]],
    font_size: float,
    *,
    bold: bool = False,
    color: str = "243247",
    style: dict | None = None,
    from_right: bool = False,
    bullets: bool = False,
) -> None:
    """Write paragraphs; from_right places text without a direction of its own, such as numbers."""
    frame.clear()
    frame.word_wrap = True
    frame.auto_size = MSO_AUTO_SIZE.NONE
    frame.vertical_anchor = MSO_ANCHOR.TOP
    frame.margin_left = frame.margin_right = Inches(0.1)
    frame.margin_top = frame.margin_bottom = Inches(0.05)
    for index, contents in enumerate(paragraphs):
        paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
        paragraph.line_spacing = 1.2
        paragraph.space_before = paragraph.space_after = Pt(0)
        direction = right_to_left("".join(piece.text for piece in contents))
        if from_right if direction is None else direction:
            paragraph.alignment = PP_ALIGN.RIGHT
            paragraph._p.get_or_add_pPr().set("rtl", "1")
        if bullets:
            _add_bullet(paragraph)
        for text, url, own_style in contents:
            look = (style or {}) | own_style
            run = paragraph.add_run()
            run.text = text
            run.font.name = "Arial"
            run.font.size = Pt(font_size)
            run.font.bold = bold
            run.font.color.rgb = RGBColor.from_string(color)
            if url:
                run.hyperlink.address = url
                run.font.underline = True
            _format_run(run, look)
            if "align" in look:
                _place(paragraph, look["align"])


BULLET_INDENT = Inches(0.3)
# Where a slide's title stands, in inches: x, y, width and height.
TITLE_BOUNDS = (0.5, 0.3, 12.3, 1.0)


def _are_points(paragraphs: list[list[_Piece]]) -> bool:
    """Whether a slide's body is a list whose points still need their bullets."""
    texts = ["".join(piece.text for piece in contents).strip() for contents in paragraphs]
    return len(texts) > 1 and not any(
        # Text that brings its own mark or number, or is set apart by empty lines, stays as written.
        not text
        or unicodedata.category(text[0]) in {"Po", "Pd", "So", "Sm"}
        or _NUMBERED.match(text)
        for text in texts
    )


_NUMBERED = re.compile(r"\(?\w{1,3}[.):]\s")


def _add_bullet(paragraph) -> None:
    properties = paragraph._p.get_or_add_pPr()
    # In a right-to-left paragraph the same margin counts from the right.
    properties.set("marL", str(BULLET_INDENT))
    properties.set("indent", str(-BULLET_INDENT))
    for tag, attributes in (
        ("a:buFont", {"typeface": "Arial"}),
        ("a:buChar", {"char": "•"}),
    ):
        bullet = OxmlElement(tag)
        for name, value in attributes.items():
            bullet.set(name, value)
        properties.append(bullet)


def _number_slides(presentation, layout) -> None:
    """Show each slide's number at the bottom right, from the layout: a slide that moves gets its
    new number, and the slides themselves hold only their own content."""
    width, height = Inches(1), Inches(0.35)
    box = layout.shapes._spTree.add_textbox(
        max((int(value) for value in layout._element.xpath("//@id") if value.isdigit()), default=1)
        + 1,
        "Slide number",
        presentation.slide_width - width - Inches(0.5),
        presentation.slide_height - height - Inches(0.15),
        width,
        height,
    )
    body = box.get_or_add_txBody()
    paragraph = body.p_lst[0]
    paragraph.append(parse_xml(f'<a:pPr {nsdecls("a")} algn="r"/>'))
    paragraph.append(
        parse_xml(
            f'<a:fld {nsdecls("a")} id="{{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}}" type="slidenum">'
            '<a:rPr lang="en-US" sz="1100"><a:solidFill><a:srgbClr val="6B7785"/></a:solidFill>'
            '<a:latin typeface="Arial"/></a:rPr><a:t>‹#›</a:t></a:fld>'
        )
    )


def _format_run(run, style: dict) -> None:
    for name in text_format.SWITCHES:
        if name in style:
            setattr(run.font, name, style[name])
    if "font_size" in style:
        run.font.size = Pt(style["font_size"])
    if "font_color" in style:
        run.font.color.rgb = RGBColor.from_string(style["font_color"][1:].upper())


def _place(paragraph, align: str) -> None:
    paragraph.alignment = getattr(PP_ALIGN, align.upper())


def create(spec: dict, output: Path, workspace: Path, *, read_guard=None) -> dict:
    """Create a bounded, editable deck at a caller-owned staging path."""
    _keys(spec, {"title", "slides"}, "presentation")
    slides = spec.get("slides")
    if not isinstance(slides, list) or not 1 <= len(slides) <= MAX_SLIDES:
        raise ValueError(f"slides must contain 1 to {MAX_SLIDES} slide objects")
    presentation = Presentation()
    presentation.slide_width, presentation.slide_height = Inches(13.333333), Inches(7.5)
    title = _text(spec.get("title", ""), "title")
    if len(title) > 255:
        raise ValueError("Presentation metadata title must be at most 255 characters")
    presentation.core_properties.title = title
    # With a title, a slide has a real title field: outlines and screen readers go by it.
    titled, untitled = presentation.slide_layouts[5], presentation.slide_layouts[6]
    place = titled.placeholders[0]
    place.left, place.top, place.width, place.height = map(Inches, TITLE_BOUNDS)
    if len(slides) > 1:
        _number_slides(presentation, titled)
        _number_slides(presentation, untitled)
    total_text = 0
    chart_count = 0
    notes: dict[int, str] = {}
    for slide_number, slide_spec in enumerate(slides, 1):
        _keys(slide_spec, {"title", "body", "elements", "speaker_notes"}, "slide")
        if "speaker_notes" in slide_spec:
            notes[slide_number] = _text(slide_spec["speaker_notes"], "speaker_notes")
            total_text += len(notes[slide_number])
        elements = slide_spec.get("elements", [])
        if not isinstance(elements, list):
            raise ValueError("elements must be a list")
        elements = [(element, None) for element in elements]
        if "title" in slide_spec:
            elements.insert(
                0,
                (
                    {
                        "type": "text",
                        "paragraphs": [slide_spec["title"]],
                        **dict(zip(("x", "y", "width", "height"), TITLE_BOUNDS, strict=True)),
                        "font_size": 32,
                        "bold": True,
                    },
                    24,
                ),
            )
        if "body" in slide_spec:
            body = slide_spec["body"]
            if isinstance(body, list):
                if len(body) > 100:
                    raise ValueError("body must have at most 100 paragraphs")
            elements.insert(
                1 if "title" in slide_spec else 0,
                (
                    {
                        "type": "text",
                        "paragraphs": body if isinstance(body, list) else [body],
                        "x": 0.6,
                        "y": 1.5,
                        "width": 12.1,
                        "height": 5.4,
                        "font_size": 24,
                        "bullets": True,
                    },
                    16,
                ),
            )
        if not 1 <= len(elements) <= MAX_SHAPES:
            raise ValueError(f"Each slide must contain 1 to {MAX_SHAPES} shapes")
        slide = presentation.slides.add_slide(titled if "title" in slide_spec else untitled)
        title_shape = slide.shapes.title
        if slide_number == 1:
            # The opening slide goes without its number.
            slide._element.set("showMasterSp", "0")
        for element, preset_minimum in elements:
            if not isinstance(element, dict):
                raise ValueError("Each element must be an object")
            kind = element.get("type")
            common = {"type", "x", "y", "width", "height"}
            allowed = {
                "text": {"text", "runs", "paragraphs", "font_size", "bold", "color", "format"},
                "table": {"rows", "font_size", "header"},
                "image": {"path"},
                "chart": set(charts.FIELDS),
            }
            if not isinstance(kind, str) or kind not in allowed:
                raise ValueError("Supported element types are text, table, image and chart")
            preset = {"bullets"} if preset_minimum is not None else set()
            _keys(element, common | allowed[kind] | preset, "element")
            x, y, width, height = _bounds(
                element, presentation.slide_width, presentation.slide_height
            )
            if kind == "text":
                if sum(field in element for field in ("text", "runs", "paragraphs")) != 1:
                    raise ValueError("A text element requires one of text, runs or paragraphs")
                if "runs" in element:
                    values = [{"runs": element["runs"]}]
                elif "paragraphs" in element:
                    values = element["paragraphs"]
                else:
                    values = [element["text"]]
                paragraphs, characters = _text_content(values, "text")
                size = _number(element.get("font_size", 24), "font_size", 10, 72)
                bold = _bool(element.get("bold", False), "bold")
                style = text_format.parse(element["format"]) if "format" in element else {}
                color = element.get("color", "243247")
                if not isinstance(color, str) or not re.fullmatch(r"[0-9A-Fa-f]{6}", color):
                    raise ValueError("color must be six hexadecimal RGB digits")
                _check_text_frame(width, height)
                bullets = element.get("bullets", False) and _are_points(paragraphs)
                if preset_minimum is not None:
                    size = preset_font_size(
                        paragraphs,
                        (width - bullets * BULLET_INDENT) / EMU_PER_INCH * 72 - 14.4,
                        height / EMU_PER_INCH * 72 - 7.2,
                        int(size),
                        preset_minimum,
                        bold=bold,
                    )
                # The title is the first element.
                is_title = title_shape is not None
                shape = title_shape if is_title else slide.shapes.add_textbox(x, y, width, height)
                title_shape = None
                _write_text(
                    shape.text_frame,
                    paragraphs,
                    size,
                    bold=bold,
                    color=color,
                    style=style,
                    bullets=bullets,
                )
                if is_title:
                    shape.left, shape.top, shape.width, shape.height = x, y, width, height
                    for paragraph in shape.text_frame.paragraphs:
                        # A title field centres text that says nothing about it.
                        paragraph.alignment = paragraph.alignment or PP_ALIGN.LEFT
                total_text += characters
            elif kind == "table":
                rows = element.get("rows")
                if (
                    not isinstance(rows, list)
                    or not 1 <= len(rows) <= 20
                    or not isinstance(rows[0], list)
                    or not 1 <= len(rows[0]) <= 10
                ):
                    raise ValueError("Table must have 1 to 20 rows and 1 to 10 columns")
                columns = len(rows[0])
                if any(not isinstance(row, list) or len(row) != columns for row in rows):
                    raise ValueError("Table rows must have equal column counts")
                size = _number(element.get("font_size", 16), "font_size", 10, 36)
                header = _bool(element.get("header", True), "header")
                table = slide.shapes.add_table(len(rows), columns, x, y, width, height).table
                contents = [[_text_content([value], "table cell") for value in row] for row in rows]
                texts = [
                    ["".join(piece.text for line in cell for piece in line) for cell, _ in row]
                    for row in contents
                ]
                numbers = number_columns(texts[1:] if header else texts)
                # The text's average character is about 0.56 em wide.
                widths = column_widths(texts, width, EMU_PER_INCH / 72 * size * 0.56)
                for column, column_width in zip(table.columns, widths, strict=True):
                    column.width = column_width
                from_right = bool(
                    right_to_left(
                        "".join(
                            text
                            for row in contents
                            for paragraphs, _ in row
                            for paragraph in paragraphs
                            for text, *_ in paragraph
                        )
                    )
                )
                if from_right:
                    table._tbl.tblPr.set("rtl", "1")
                for r, row in enumerate(contents):
                    for c, (paragraphs, characters) in enumerate(row):
                        _check_text_frame(widths[c], height // len(rows))
                        cell = table.cell(r, c)
                        _write_text(
                            cell.text_frame,
                            paragraphs,
                            size,
                            bold=header and r == 0,
                            color="FFFFFF" if header and r == 0 else "243247",
                            style={"align": "right"} if c in numbers else None,
                            from_right=from_right,
                        )
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = RGBColor.from_string(
                            "243247" if header and r == 0 else ("EEF2F6" if r % 2 else "FFFFFF")
                        )
                        total_text += characters
                table.first_row = header
            elif kind == "chart":
                chart_count += 1
                if chart_count > charts.MAX_CHARTS:
                    raise ValueError(f"A presentation can hold at most {charts.MAX_CHARTS} charts")
                chart = charts.parse(
                    {key: value for key, value in element.items() if key not in common - {"type"}},
                    f"Slide {slide_number} chart",
                )
                charts.add_slide_chart(slide.shapes, chart, x, y, width, height)
                total_text += chart.text_length()
            else:
                if read_guard is not None:
                    read_guard(element.get("path"))
                data, pixel_width, pixel_height = image_bytes(element.get("path"), workspace)
                scale = min(width / pixel_width, height / pixel_height)
                image_width, image_height = round(pixel_width * scale), round(pixel_height * scale)
                slide.shapes.add_picture(
                    io.BytesIO(data),
                    x + (width - image_width) // 2,
                    y + (height - image_height) // 2,
                    image_width,
                    image_height,
                )
            if total_text > MAX_TOTAL_TEXT:
                raise ValueError(f"Presentation exceeds {MAX_TOTAL_TEXT} text characters")
    package = io.BytesIO()
    presentation.save(package)
    infos, comment, parts = _package(package.getvalue())
    if any(text.strip() for text in notes.values()):
        _restructure(parts, [], notes)
    _write_package(output, infos, comment, parts)
    result = inspect(output)
    result["status"] = "created"
    return result


def _plain_paragraph(paragraph) -> bool:
    return len(paragraph.runs) <= 1 and all(
        child.tag.rsplit("}", 1)[-1] in {"pPr", "r", "endParaRPr"} for child in paragraph._p
    )


def _plain_frame(frame) -> bool:
    return len(frame.paragraphs) == 1 and _plain_paragraph(frame.paragraphs[0])


def _write_line(paragraph, text: str) -> None:
    run = paragraph.runs[0] if paragraph.runs else paragraph.add_run()
    run.text = text


def _replace_lines(frame, lines: list[str]) -> None:
    """Give the frame these lines. Those it already has stay as they are; a changed line keeps its
    paragraph's format, and a new one takes that of the line beside it."""
    old = list(frame.paragraphs)
    steps = SequenceMatcher(None, [p.text for p in old], lines, autojunk=False).get_opcodes()
    # Every paragraph to change is looked at first, so a refusal changes nothing.
    for step, start, end, new_start, new_end in steps:
        if step in ("replace", "insert") and any("\v" in line for line in lines[new_start:new_end]):
            raise ValueError("A new or changed line can't hold a line break")
        for index in range(
            start, min(end, start + new_end - new_start) if step == "replace" else start
        ):
            if not _plain_paragraph(old[index]):
                raise ValueError(
                    f"Line {index + 1} has several runs, a link or a field. Keep it as it is in the "
                    "list, and change it by its paragraph and run in another edit"
                )
    for step, start, end, new_start, new_end in steps:
        if step == "equal":
            continue
        changed = min(end - start, new_end - new_start)
        for offset in range(changed):
            _write_line(old[start + offset], lines[new_start + offset])
        for paragraph in old[start + changed : end]:
            paragraph._p.getparent().remove(paragraph._p)
        beside = old[start + changed - 1] if start + changed else old[0]
        after = beside._p if start + changed else None
        for line in lines[new_start + changed : new_end]:
            element = deepcopy(beside._p)
            for child in list(element):
                if child.tag.rsplit("}", 1)[-1] not in {"pPr", "r", "endParaRPr"}:
                    element.remove(child)
            for run in element.r_lst[1:]:
                element.remove(run)
            for link in element.xpath(".//a:hlinkClick | .//a:hlinkMouseOver"):
                link.getparent().remove(link)  # The old words' link is not the new ones'.
            if after is None:
                old[0]._p.addprevious(element)
            else:
                after.addnext(element)
            after = element
            _write_line(_Paragraph(element, beside._parent), line)


def _frame_info(frame) -> dict:
    return {
        "text": frame.text,
        "text_sha256": shown_digest(_hash(frame.text)),
        "whole_text_editable": all(map(_plain_paragraph, frame.paragraphs)),
        "paragraphs": [
            {
                "paragraph": p_index,
                "text": paragraph.text,
                "text_sha256": shown_digest(_hash(paragraph.text)),
                "runs": [
                    {
                        "run": r_index,
                        "text": run.text,
                        "text_sha256": shown_digest(_hash(run.text)),
                        **({"url": url} if (url := run_url(run._r, run.part)) else {}),
                    }
                    for r_index, run in enumerate(paragraph.runs, 1)
                ],
            }
            for p_index, paragraph in enumerate(frame.paragraphs, 1)
        ],
    }


def _load(source: Path, members: dict | None = None):
    """Open a deck. `members` receives the package part of each slide, by slide id: python-pptx
    renames the slide parts after their order as soon as the slides are read, and a deck whose
    slides were moved has them in another order in the file."""
    try:
        presentation = Presentation(str(source))
        if members is not None:
            main = presentation.part
            members.update(
                {
                    entry.id: str(main.related_part(entry.rId).partname).lstrip("/")
                    for entry in presentation._element.get_or_add_sldIdLst()
                }
            )
        if not 1 <= len(presentation.slides) <= MAX_EXISTING_SLIDES:
            raise ValueError(f"Presentation must contain 1 to {MAX_EXISTING_SLIDES} slides")
        characters, text_nodes, cells = 0, 0, 0
        for slide in presentation.slides:
            queue = [(shape, 0) for shape in slide.shapes]
            count = 0
            while queue:
                shape, depth = queue.pop()
                count += 1
                if count > MAX_SHAPES or depth > 8:
                    raise ValueError("Presentation exceeds shape or group-depth limits")
                frames = [shape.text_frame] if shape.has_text_frame else []
                if shape.has_table:
                    table = shape.table
                    if len(table.rows) > 100 or len(table.columns) > 100:
                        raise ValueError("Presentation table exceeds inspection limits")
                    cells += len(table.rows) * len(table.columns)
                    if cells > 5000:
                        raise ValueError("Presentation exceeds 5000 table cells")
                    frames.extend(cell.text_frame for row in table.rows for cell in row.cells)
                for frame in frames:
                    characters += len(frame.text)
                    text_nodes += sum(1 + len(p.runs) for p in frame.paragraphs)
                    characters += sum(
                        len(click_url(link, shape.part) or "")
                        for link in frame._txBody.xpath(".//a:hlinkClick")
                    )
                characters += len(shape_url(shape) or "")
                if _shape_type(shape) == MSO_SHAPE_TYPE.GROUP:
                    queue.extend((child, depth + 1) for child in shape.shapes)
                if characters > MAX_TOTAL_TEXT or text_nodes > 20_000:
                    raise ValueError("Presentation exceeds text inspection limits")
        return presentation
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Cannot read a supported PPTX presentation") from exc


def inspect(source: Path) -> dict:
    """Return package text and stable locators; no visual-verification claim."""
    presentation = _load(source)
    slides = []
    chart_count = 0
    overlap_count = 0
    overlap_examples = []
    for index, slide in enumerate(presentation.slides, 1):
        shapes = []
        text_boxes = []
        for shape in slide.shapes:
            bounds = _saved_bounds(shape)
            item = {
                "shape_id": shape.shape_id,
                "name": shape.name,
                "type": str(_shape_type(shape) or "OTHER"),
                "bounds_inches": bounds
                and {
                    "x": shape.left / EMU_PER_INCH,
                    "y": shape.top / EMU_PER_INCH,
                    "width": shape.width / EMU_PER_INCH,
                    "height": shape.height / EMU_PER_INCH,
                },
                "outside_slide": bounds is not None
                and (
                    shape.left < 0
                    or shape.top < 0
                    or shape.left + shape.width > presentation.slide_width
                    or shape.top + shape.height > presentation.slide_height
                ),
                "text_editable": bool(shape.has_text_frame),
            }
            if target := shape_url(shape):
                item["url"] = target
            if shape.has_text_frame:
                item.update(_frame_info(shape.text_frame))
                if bounds and _is_text_box(shape) and item["text"].strip():
                    text_boxes.append(
                        _TextBounds(
                            shape.shape_id,
                            shape.left,
                            shape.top,
                            shape.left + shape.width,
                            shape.top + shape.height,
                        )
                    )
            elif shape.has_table:
                item["cells"] = [
                    {
                        "row": r,
                        "column": c,
                        "merged": cell.is_merge_origin or cell.is_spanned,
                        **_frame_info(cell.text_frame),
                    }
                    for r, row in enumerate(shape.table.rows, 1)
                    for c, cell in enumerate(row.cells, 1)
                ]
            elif _shape_type(shape) == MSO_SHAPE_TYPE.GROUP:
                item["texts"] = _group_texts(shape)
                item["unsupported_edit_reason"] = (
                    "Grouped shapes are preserved; text editing inside groups is unsupported"
                )
            elif getattr(shape, "has_chart", False) and chart_count < charts.MAX_CHARTS:
                chart_count += 1
                item["chart"] = charts.summarize(shape.chart.part.blob)
                item["unsupported_edit_reason"] = (
                    "Charts are preserved; make the deck again to change a chart's data"
                )
            else:
                item["unsupported_edit_reason"] = "This shape is not a supported text target"
            shapes.append(item)
        for a, b in combinations(text_boxes, 2):
            width = min(a.right, b.right) - max(a.left, b.left)
            height = min(a.bottom, b.bottom) - max(a.top, b.top)
            if width > 0 and height > 0:
                overlap_count += 1
                if len(overlap_examples) < MAX_OVERLAP_EXAMPLES:
                    overlap_examples.append(
                        {
                            "slide": index,
                            "shape_ids": [a.shape_id, b.shape_id],
                            "width_inches": width / EMU_PER_INCH,
                            "height_inches": height / EMU_PER_INCH,
                        }
                    )
        record = {"slide": index, "slide_id": slide.slide_id, "shapes": shapes}
        if slide.element.get("show") in ("0", "false"):
            record["hidden"] = True
        if slide.has_notes_slide:
            frame = slide.notes_slide.notes_text_frame
            if frame is not None and frame.text.strip():
                record["speaker_notes"] = frame.text
        slides.append(record)
    return {
        "format": "pptx",
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "slide_count": len(slides),
        "text_editing": TEXT_EDITING,
        "slides": slides,
        "visual_review": "not_performed",
        "text_overflow": "not_verified",
        "geometry_check": "unrotated_shape_bounds_only",
        "text_box_overlaps": {"count": overlap_count, "examples": overlap_examples},
        "warnings": [
            "PPTX text/layout inspection is not rendered verification; use a renderer and visual review."
        ],
    }


def _group_texts(group) -> list[str]:
    """The text inside a group, in order; grouping shapes doesn't hide what they say."""
    texts = []
    for shape in group.shapes:
        if _shape_type(shape) == MSO_SHAPE_TYPE.GROUP:
            texts.extend(_group_texts(shape))
        elif shape.has_text_frame and shape.text_frame.text.strip():
            texts.append(annotated_frame(shape.text_frame))
    return texts


def _shape_type(shape):
    try:
        return shape.shape_type
    except NotImplementedError:
        # A drawing without a stated outline is valid, and python-pptx has no kind for it.
        return None


def _saved_bounds(shape) -> tuple[int, int, int, int] | None:
    """A shape's place, or None when neither it nor its slide layout gives one."""
    bounds = (shape.left, shape.top, shape.width, shape.height)
    return None if None in bounds else bounds


def _is_text_box(shape) -> bool:
    return (
        shape.has_text_frame
        and not shape.rotation
        and _shape_type(shape) in (MSO_SHAPE_TYPE.TEXT_BOX, MSO_SHAPE_TYPE.PLACEHOLDER)
    )


def _object_keys(value) -> set:
    return set(value) if isinstance(value, dict) else set()


def _package(data: bytes) -> tuple[list[ZipInfo], bytes, dict[str, bytes]]:
    with ZipFile(io.BytesIO(data)) as package:
        infos = package.infolist()
        return infos, package.comment, {info.filename: package.read(info) for info in infos}


def _write_package(
    output: Path, infos: list[ZipInfo], comment: bytes, parts: dict[str, bytes]
) -> None:
    """Write the parts, those the package had before in their old order and form."""
    known = {info.filename for info in infos}
    with ZipFile(output, "w", ZIP_DEFLATED) as package:
        for info in infos:
            if info.filename in parts:
                package.writestr(info, parts[info.filename])
        for name in parts:
            if name not in known:
                package.writestr(name, parts[name])
        package.comment = comment


#: Text people see that isn't on a slide of its own: it stays as it is, and the person is told.
_TEXT_ELSEWHERE = {
    "ppt/charts/": "a chart",
    "ppt/diagrams/data": "a SmartArt graphic",
    "ppt/slideLayouts/": "a slide layout",
    "ppt/slideMasters/": "the slide master",
}


def _pieces(paragraph) -> list[tuple[object, str, bool]]:
    """A line's runs of text; a line break and a field can't be written into."""
    pieces = []
    for child in paragraph:
        if child.tag == qn("a:br"):
            pieces.append((None, "\v", False))
        elif (text := child.find(qn("a:t"))) is not None:
            pieces.append((text, text.text or "", child.tag == qn("a:r")))
    return pieces


def _replace_everywhere(
    parts: dict[str, bytes], changes: list[tuple[str, str]], slides: list[str]
) -> tuple[list[dict], list[dict]]:
    """Make each change on every slide and in its notes: what each met, and the looks it cost."""
    found = [{"find": find, "slides": [], "times": 0} for find, _ in changes]
    inside = [0] * len(changes)
    looks_lost = []
    notes = sorted(name for name in parts if re.fullmatch(r"ppt/notesSlides/[^/]+\.xml", name))
    for name in [*slides, *notes]:
        root, changed, looks = slide_structure._xml(parts[name]), False, None
        for paragraph in root.iter(qn("a:p")):
            pieces = _pieces(paragraph)
            written, counts = places_to_write("".join(text for _, text, _ in pieces), changes)
            texts = written_over([(text, writable) for _, text, writable in pieces], written)
            if written and len(pieces) > 1:
                looks = looks or Looks(parts, name, slide_structure._xml)
                gone = mixed_looks.lost(
                    [
                        (text, looks.of(element) if element is not None else None)
                        for element, text, _ in pieces
                    ],
                    written,
                )
                place = {"slide": slides.index(name) + 1} if name in slides else {"notes": name}
                looks_lost += [{**place, **lost} for lost in gone]
            for index, (times, longer) in enumerate(counts):
                inside[index] += longer
                found[index]["times"] += times
                number = slides.index(name) + 1 if times and name in slides else None
                if number and number not in found[index]["slides"]:
                    found[index]["slides"].append(number)
            for (element, before, _), after in zip(pieces, texts, strict=True):
                if element is not None and before != after:
                    element.text, changed = after, True
        if changed:
            parts[name] = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True
            )
    for change, longer in zip(found, inside, strict=True):
        elsewhere = {
            place
            for name, part in parts.items()
            for start, place in _TEXT_ELSEWHERE.items()
            if name.startswith(start) and name.endswith(".xml")
            for paragraph in slide_structure._xml(part).iter(qn("a:p"))
            if whole_matches("".join(text for _, text, _ in _pieces(paragraph)), change["find"])[0]
        }
        if longer:
            change["left_inside_longer_words"] = longer
        if elsewhere:
            change["tell_the_person_it_still_stands_in"] = sorted(elsewhere)
        if not change["times"]:
            raise ValueError(
                f"{change['find']!r} is on no slide and in no notes"
                + (" as words of its own, only inside longer ones" if longer else "")
                + (f". It stands in {', '.join(sorted(elsewhere))}" if elsewhere else "")
                + ". inspect shows how the deck writes it."
            )
    return found, looks_lost


def _restructure(parts: dict[str, bytes], structure: list, notes: dict[int, str]) -> dict:
    """Add, move and remove slides and write speaker notes, by the numbers in the inspected deck."""
    deck = slide_structure.Deck(parts, _text)
    originals = {number: parts[member] for number, member in enumerate(deck.members, 1)}
    added, moved, removed = [], [], []
    for action, value in structure:
        if action == "add_slide":
            source = value.get("copy_of", value.get("after")) if isinstance(value, dict) else None
            slide = originals.get(source or 1) if type(source) is int else None
            if slide is None:
                raise ValueError("add_slide needs after, and copy_of when after is not a slide")
            own_notes = _text(value.get("speaker_notes", ""), "speaker_notes")
            added.append(deck.add(value, slide))
            if own_notes.strip():
                slide_notes.write(deck, added[-1]["part"], own_notes)
        elif action == "move_slide":
            moved.append(deck.move(value))
    for number, text in notes.items():
        # A slide without notes has nothing to empty.
        if text.strip() or slide_notes.of(deck, deck.members[number - 1]):
            slide_notes.write(deck, deck.members[number - 1], text)
    # Last, so a slide can be the pattern for a new one and be removed in the same revision.
    for action, value in structure:
        if action == "remove_slide":
            removed.append(deck.remove(value))
    deck.finish()
    return {"added_slides": added, "moved_slides": moved, "removed_slides": removed}


def edit(source: Path, spec: dict, output: Path, workspace: Path) -> dict:
    """Edit the inspected version, preserving unrelated package members."""
    del workspace  # No asset reads or external operations during edits.
    if source.resolve() == output.resolve() or (output.exists() and source.samefile(output)):
        raise ValueError("Editing requires a new output file; the original must be preserved")
    misplaced = sorted(_object_keys(spec) & set(slide_structure.ACTIONS))
    if misplaced:
        raise ValueError(
            f"{', '.join(misplaced)} must be entries of the edits list, each in its own object: "
            f'{{"edits": [{{"{misplaced[0]}": ...}}]}}'
        )
    _keys(spec, {"expected_source_sha256", "edits"}, "edit specification")
    original = source.read_bytes()
    require_digest(
        spec.get("expected_source_sha256"),
        hashlib.sha256(original).hexdigest(),
        "expected_source_sha256",
        "Stale source: expected_source_sha256 does not match",
    )
    edits = spec.get("edits")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 200:
        raise ValueError("edits must contain 1 to 200 changes")
    members: dict[int, str] = {}
    presentation = _load(source, members)
    changed_parts = {}
    targets = set()
    structure = []
    notes: dict[int, str] = {}
    everywhere: list[tuple[str, str]] = []
    for change in edits:
        if "find" in _object_keys(change):
            _keys(change, {"find", "replace"}, "edit of every slide")
            find, replacement = (
                _text(change["find"], "find"),
                _text(change.get("replace"), "replace"),
            )
            if "\n" in find + replacement:
                raise ValueError("find and replace each take words of one line")
            everywhere.append((find, replacement))
            continue
        action = next((a for a in slide_structure.ACTIONS if a in _object_keys(change)), None)
        if action:
            _keys(change, {action}, "slide edit")
            structure.append((action, change[action]))
            continue
        if isinstance(change, dict) and change.get("action") in slide_structure.ACTIONS:
            name = change["action"]
            raise ValueError(f'Write this change as {{"{name}": ...}}, without an action field')
        if "speaker_notes" in _object_keys(change):
            _keys(change, {"slide", "speaker_notes"}, "speaker notes edit")
            number = _integer(change.get("slide"), "slide", 1, len(presentation.slides))
            if number in notes:
                raise ValueError("Give the speaker notes of a slide once")
            notes[number] = _text(change["speaker_notes"], "speaker_notes")
            targets.add((number, "speaker_notes"))
            continue
        _keys(
            change,
            {
                "slide",
                "shape_id",
                "row",
                "column",
                "paragraph",
                "run",
                "expected_text_sha256",
                "text",
                "format",
                "bounds",
            },
            "slide edit",
        )
        slide_index = _integer(change.get("slide"), "slide", 1, len(presentation.slides))
        slide = presentation.slides[slide_index - 1]
        shape_id = _integer(change.get("shape_id"), "shape_id", 1, 2**32 - 1)
        shape = next((item for item in slide.shapes if item.shape_id == shape_id), None)
        if shape is None:
            raise ValueError("Unknown shape_id on the selected slide")
        if "bounds" in change:
            _keys(change, {"slide", "shape_id", "bounds"}, "layout edit")
            if not _is_text_box(shape):
                raise ValueError("Layout edits require an unrotated text box or text placeholder.")
            bounds = _keys(change["bounds"], {"x", "y", "width", "height"}, "text box bounds")
            target = (slide_index, shape_id, "bounds")
            if target in targets:
                raise ValueError("Only one layout edit per shape is supported")
            targets.add(target)
            shape.left, shape.top, shape.width, shape.height = _bounds(
                bounds, presentation.slide_width, presentation.slide_height
            )
            changed_parts[members[slide.slide_id]] = slide.part
            continue
        style = text_format.parse(change["format"]) if "format" in change else {}
        only_look = bool(style) and "text" not in change
        text = change.get("text")
        lines = None
        if only_look:
            text = ""
        elif "paragraph" not in change and (isinstance(text, list) or "\n" in str(text)):
            lines = [
                # Inspect shows a line break inside a line as this control character.
                _text(line, "each line of the replacement text")
                if not isinstance(line, str) or "\v" not in line
                else line
                for line in (text if isinstance(text, list) else text.split("\n"))
            ]
            if not 1 <= len(lines) <= 100 or any("\n" in line for line in lines):
                raise ValueError("Give 1 to 100 lines, each without line breaks")
        else:
            text = _text(text, "replacement text")
        if ("row" in change) != ("column" in change) or ("paragraph" in change) != (
            "run" in change
        ):
            raise ValueError("row/column and paragraph/run locators must be supplied in pairs")
        width, height = (_saved_bounds(shape) or (None,) * 4)[2:]
        if "row" in change:
            if not shape.has_table:
                raise ValueError("row/column requires a table")
            table = shape.table
            row = _integer(change["row"], "row", 1, len(table.rows))
            column = _integer(change["column"], "column", 1, len(table.columns))
            cell = table.cell(row - 1, column - 1)
            if cell.is_merge_origin or cell.is_spanned:
                raise ValueError("Merged table cells cannot be edited")
            frame = cell.text_frame
            width, height = table.columns[column - 1].width, table.rows[row - 1].height
        elif shape.has_text_frame:
            frame = shape.text_frame
        else:
            raise ValueError("Selected shape is not an editable text target")
        place = (slide_index, shape_id, change.get("row"), change.get("column"))
        whole = (*place, None, None)
        target = (*place, change.get("paragraph"), change.get("run"))
        # Disallow overlapping edits to make every expected hash refer to source content.
        # Runs hold separate text, so a shape can have several of them changed at once.
        if target in targets:
            raise ValueError(
                f"Slide {slide_index}, shape {shape_id}: this text is changed twice. "
                "Give one edit with its final text"
            )
        if whole in targets or (target == whole and any(t[:4] == place for t in targets)):
            raise ValueError(
                f"Slide {slide_index}, shape {shape_id}: replace either the whole text or "
                "single runs, not both"
            )
        targets.add(target)
        if "paragraph" in change:
            p = _integer(change["paragraph"], "paragraph", 1, len(frame.paragraphs))
            paragraph = frame.paragraphs[p - 1]
            r = _integer(change["run"], "run", 1, len(paragraph.runs))
            run = paragraph.runs[r - 1]
            if "\n" in text:
                raise ValueError("Run replacement must not contain paragraph breaks")
            previous = run.text
            formatted = [(paragraph, [run])]
        elif only_look:
            previous = frame.text
            formatted = [(paragraph, paragraph.runs) for paragraph in frame.paragraphs]
            run = None
        elif lines is not None:
            previous = frame.text
        else:
            if not _plain_frame(frame):
                raise ValueError(
                    "This text has several lines or runs. Give text as the list of all its lines, "
                    "or name the paragraph and run to change; one text for all of it would discard "
                    "formatting or fields"
                )
            paragraph = frame.paragraphs[0]
            run = paragraph.runs[0] if paragraph.runs else None
            previous = frame.text
        require_digest(
            change.get("expected_text_sha256"),
            _hash(previous),
            f"expected_text_sha256 of slide {slide_index}, shape {shape_id}",
            "Stale text: expected_text_sha256 does not match the selected target",
        )
        if lines is not None:
            _replace_lines(frame, lines)
            formatted = [(paragraph, paragraph.runs) for paragraph in frame.paragraphs]
        elif not only_look:
            if run is None:
                run = paragraph.add_run()
            font_size = run.font.size or paragraph.font.size
            run.text = text
            if width is not None and _plain_frame(frame) and font_size is not None:
                _check_text_frame(width, height)
            formatted = [(paragraph, [run])]
        elif not any(runs for _, runs in formatted):
            raise ValueError("The selected target has no text to format")
        for styled, runs in formatted if style else ():
            if "align" in style:
                _place(styled, style["align"])
            for piece in runs:
                _format_run(piece, style)
        changed_parts[members[slide.slide_id]] = slide.part
    # Recheck the source before output creation. Publication is the caller's job.
    if source.read_bytes() != original:
        raise ValueError("Source changed while preparing edits")
    infos, comment, parts = _package(original)
    before = dict(parts)
    parts.update({name: part.blob for name, part in changed_parts.items()})
    replaced, looks_lost = (
        _replace_everywhere(parts, everywhere, list(members.values())) if everywhere else ([], [])
    )
    receipt = _restructure(parts, structure, notes) if structure or notes else {}
    if replaced:
        receipt["replaced_everywhere"] = replaced
        receipt.update(mixed_looks.report(looks_lost))
    _write_package(output, infos, comment, parts)
    result = inspect(output)
    result.update(
        status="edited",
        edits_applied=len(edits),
        edited_slides=sorted(
            {target[0] for target in targets}.union(*(change["slides"] for change in replaced))
        ),
        changed_package_parts=sorted(
            name for name in {*before, *parts} if before.get(name) != parts.get(name)
        ),
        preservation="Unchanged ZIP member payloads copied verbatim; selected slide XML reserialized",
        **receipt,
    )
    return result
