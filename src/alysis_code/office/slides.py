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
import warnings
from itertools import combinations
from pathlib import Path
from typing import NamedTuple
from zipfile import ZipFile

from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE
from pptx.util import Inches, Pt

from . import charts
from .slide_layout import preset_font_size
from .slide_links import click_url, run_url, shape_url
from .source_links import source_url

MAX_SLIDES = 50
MAX_SHAPES = 100
MAX_OVERLAP_EXAMPLES = 20
MAX_TEXT = 20_000
MAX_TOTAL_TEXT = 200_000
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000
EMU_PER_INCH = 914400


class _TextBounds(NamedTuple):
    shape_id: int
    left: int
    top: int
    right: int
    bottom: int


TEXT_EDITING = (
    "whole_text_editable describes whether this tool can replace the entire text frame in one "
    "operation. For multi-paragraph or multi-run text, select the paragraph and run to preserve "
    "formatting. People can edit this native text directly in PowerPoint."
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
            "font_size": 24,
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
        ],
    },
    "locators": "slide, paragraph, run, row and column are 1-based; shape_id is the PPTX shape ID. Include both paragraph and run for precise run edits. Include both row and column for a table cell.",
    "text_editing": TEXT_EDITING,
    "source_links": "Use short clickable labels for observed sources. Body paragraphs and table "
    "cells accept a string or {runs: [{text, url?}, ...]}. A positioned text element accepts text, "
    "runs or paragraphs. Each url is an absolute http, https or mailto address. Inspect returns "
    "saved run and shape URLs. Put references in a short row when a slide has several sources.",
    "preset_layout": "The built-in title and body select a readable font size for the available "
    "space. A body that will not fit at 16 pt should be shortened, split across slides or arranged "
    "with positioned elements. Positioned text keeps its requested font size. Render to verify fit.",
    "limits": {
        "slides": MAX_SLIDES,
        "shapes_per_slide": MAX_SHAPES,
        "characters_per_text": MAX_TEXT,
        "characters_total": MAX_TOTAL_TEXT,
        "table_rows": 20,
        "table_columns": 10,
        "inspection": "At most 5000 table cells, 20000 paragraph/run nodes, 8 group levels; imported tables at most 100 rows and 100 columns.",
        "images": "Local workspace PNG/JPEG only, <=20 MiB, <=25 million pixels; contain-fit preserves aspect ratio.",
        "editing": "Whole-target replacement requires one paragraph and at most one plain run. Rich text requires a paragraph/run locator. Grouped shapes, fields, merged cells and non-text shapes cannot be edited.",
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
        raise ValueError(f"Unsupported {label} fields: {', '.join(sorted(map(str, unknown)))}")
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


def _text_content(values: list, label: str) -> tuple[list[list[tuple[str, str | None]]], int]:
    """One editable paragraph per source line, with links attached to their own labels."""
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("Provide at most 100 text paragraphs")
    paragraphs = []
    characters = max(0, len(values) - 1)
    for value in values:
        if isinstance(value, dict):
            _keys(value, {"runs"}, label)
            runs = value.get("runs")
            if not isinstance(runs, list) or not 1 <= len(runs) <= 256:
                raise ValueError("Provide 1-256 inline runs")
        else:
            runs = [{"text": value}]
        current = []
        for run in runs:
            _keys(run, {"text", "url"}, "inline run")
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
                current.append((part, url))
                characters += len(part) + len(url or "") + int(index > 0)
                if characters > MAX_TEXT:
                    raise ValueError(
                        f"{label} must be text with at most {MAX_TEXT} characters including source URLs"
                    )
        paragraphs.append(current)
    return paragraphs, characters


def _write_text(
    frame,
    paragraphs: list[list[tuple[str, str | None]]],
    font_size: float,
    *,
    bold: bool = False,
    color: str = "243247",
) -> None:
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
        for text, url in contents:
            run = paragraph.add_run()
            run.text = text
            run.font.name = "Arial"
            run.font.size = Pt(font_size)
            run.font.bold = bold
            run.font.color.rgb = RGBColor.from_string(color)
            if url:
                run.hyperlink.address = url
                run.font.underline = True


def _image_bytes(value: object, workspace: Path) -> tuple[bytes, int, int]:
    if not isinstance(value, str) or not value or ":" in value or "\\" in value:
        raise ValueError("Image path must be a relative workspace path")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Image path must be inside the workspace without traversal")
    root = workspace.resolve()
    candidate = root
    for part in relative.parts:
        candidate /= part
        if candidate.is_symlink():
            raise ValueError("Image path must not contain symbolic links")
    if not candidate.resolve().is_relative_to(root) or not candidate.is_file():
        raise ValueError("Image must be a regular file inside the workspace")
    info = candidate.stat()
    if info.st_size > MAX_IMAGE_BYTES:
        raise ValueError("Image must be at most 20 MiB")
    data = candidate.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image must be at most 20 MiB")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
                if image.format not in {"PNG", "JPEG"} or width * height > MAX_IMAGE_PIXELS:
                    raise ValueError("Image must be PNG/JPEG with at most 25 million pixels")
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                image.load()
    except (
        OSError,
        SyntaxError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as exc:
        raise ValueError("Image could not be safely decoded") from exc
    return data, width, height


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
    total_text = 0
    chart_count = 0
    for slide_number, slide_spec in enumerate(slides, 1):
        _keys(slide_spec, {"title", "body", "elements"}, "slide")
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
                        "text": slide_spec["title"],
                        "x": 0.5,
                        "y": 0.3,
                        "width": 12.3,
                        "height": 1.0,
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
                        **({"paragraphs": body} if isinstance(body, list) else {"text": body}),
                        "x": 0.6,
                        "y": 1.5,
                        "width": 12.1,
                        "height": 5.4,
                        "font_size": 24,
                    },
                    16,
                ),
            )
        if not 1 <= len(elements) <= MAX_SHAPES:
            raise ValueError(f"Each slide must contain 1 to {MAX_SHAPES} shapes")
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        for element, preset_minimum in elements:
            if not isinstance(element, dict):
                raise ValueError("Each element must be an object")
            kind = element.get("type")
            common = {"type", "x", "y", "width", "height"}
            allowed = {
                "text": {"text", "runs", "paragraphs", "font_size", "bold", "color"},
                "table": {"rows", "font_size", "header"},
                "image": {"path"},
                "chart": set(charts.FIELDS),
            }
            if not isinstance(kind, str) or kind not in allowed:
                raise ValueError("Supported element types are text, table, image and chart")
            _keys(element, common | allowed[kind], "element")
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
                color = element.get("color", "243247")
                if not isinstance(color, str) or not re.fullmatch(r"[0-9A-Fa-f]{6}", color):
                    raise ValueError("color must be six hexadecimal RGB digits")
                _check_text_frame(width, height)
                if preset_minimum is not None:
                    size = preset_font_size(
                        paragraphs,
                        width / EMU_PER_INCH * 72 - 14.4,
                        height / EMU_PER_INCH * 72 - 7.2,
                        int(size),
                        preset_minimum,
                        bold=bold,
                    )
                shape = slide.shapes.add_textbox(x, y, width, height)
                _write_text(shape.text_frame, paragraphs, size, bold=bold, color=color)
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
                for r, row in enumerate(rows):
                    for c, value in enumerate(row):
                        paragraphs, characters = _text_content([value], "table cell")
                        _check_text_frame(width // columns, height // len(rows))
                        cell = table.cell(r, c)
                        _write_text(
                            cell.text_frame,
                            paragraphs,
                            size,
                            bold=header and r == 0,
                            color="FFFFFF" if header and r == 0 else "243247",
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
                data, pixel_width, pixel_height = _image_bytes(element.get("path"), workspace)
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
    presentation.save(str(output))
    result = inspect(output)
    result["status"] = "created"
    return result


def _plain_frame(frame) -> bool:
    if len(frame.paragraphs) != 1:
        return False
    paragraph = frame.paragraphs[0]
    return len(paragraph.runs) <= 1 and all(
        child.tag.rsplit("}", 1)[-1] in {"pPr", "r", "endParaRPr"} for child in paragraph._p
    )


def _frame_info(frame) -> dict:
    return {
        "text": frame.text,
        "text_sha256": _hash(frame.text),
        "whole_text_editable": _plain_frame(frame),
        "paragraphs": [
            {
                "paragraph": p_index,
                "text": paragraph.text,
                "text_sha256": _hash(paragraph.text),
                "runs": [
                    {
                        "run": r_index,
                        "text": run.text,
                        "text_sha256": _hash(run.text),
                        **({"url": url} if (url := run_url(run._r, run.part)) else {}),
                    }
                    for r_index, run in enumerate(paragraph.runs, 1)
                ],
            }
            for p_index, paragraph in enumerate(frame.paragraphs, 1)
        ],
    }


def _load(source: Path):
    try:
        presentation = Presentation(str(source))
        if not 1 <= len(presentation.slides) <= MAX_SLIDES:
            raise ValueError(f"Presentation must contain 1 to {MAX_SLIDES} slides")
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
                if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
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
            item = {
                "shape_id": shape.shape_id,
                "name": shape.name,
                "type": str(shape.shape_type),
                "bounds_inches": {
                    "x": shape.left / EMU_PER_INCH,
                    "y": shape.top / EMU_PER_INCH,
                    "width": shape.width / EMU_PER_INCH,
                    "height": shape.height / EMU_PER_INCH,
                },
                "outside_slide": shape.left < 0
                or shape.top < 0
                or shape.left + shape.width > presentation.slide_width
                or shape.top + shape.height > presentation.slide_height,
                "text_editable": bool(shape.has_text_frame),
            }
            if target := shape_url(shape):
                item["url"] = target
            if shape.has_text_frame:
                item.update(_frame_info(shape.text_frame))
                if _is_text_box(shape) and item["text"].strip():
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
            elif shape.shape_type == MSO_SHAPE_TYPE.GROUP:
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
        slides.append({"slide": index, "slide_id": slide.slide_id, "shapes": shapes})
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


def _is_text_box(shape) -> bool:
    return (
        shape.has_text_frame
        and not shape.rotation
        and shape.shape_type in (MSO_SHAPE_TYPE.TEXT_BOX, MSO_SHAPE_TYPE.PLACEHOLDER)
    )


def edit(source: Path, spec: dict, output: Path, workspace: Path) -> dict:
    """Edit the inspected version, preserving unrelated package members."""
    del workspace  # No asset reads or external operations during edits.
    if source.resolve() == output.resolve() or (output.exists() and source.samefile(output)):
        raise ValueError("Editing requires a new output file; the original must be preserved")
    _keys(spec, {"expected_source_sha256", "edits"}, "edit specification")
    original = source.read_bytes()
    if spec.get("expected_source_sha256") != hashlib.sha256(original).hexdigest():
        raise ValueError("Stale source: expected_source_sha256 does not match")
    edits = spec.get("edits")
    if not isinstance(edits, list) or not 1 <= len(edits) <= 200:
        raise ValueError("edits must contain 1 to 200 changes")
    presentation = _load(source)
    changed_parts = {}
    targets = set()
    for change in edits:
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
            changed_parts[str(slide.part.partname).lstrip("/")] = slide.part
            continue
        text = _text(change.get("text"), "replacement text")
        if ("row" in change) != ("column" in change) or ("paragraph" in change) != (
            "run" in change
        ):
            raise ValueError("row/column and paragraph/run locators must be supplied in pairs")
        width, height = shape.width, shape.height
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
        target = (slide_index, shape_id, change.get("row"), change.get("column"))
        # Disallow overlapping edits to make every expected hash refer to source content.
        if target in targets:
            raise ValueError("Only one edit per shape or table cell is supported")
        targets.add(target)
        if "paragraph" in change:
            p = _integer(change["paragraph"], "paragraph", 1, len(frame.paragraphs))
            paragraph = frame.paragraphs[p - 1]
            r = _integer(change["run"], "run", 1, len(paragraph.runs))
            run = paragraph.runs[r - 1]
            if "\n" in text:
                raise ValueError("Run replacement must not contain paragraph breaks")
            previous = run.text
        else:
            if not _plain_frame(frame):
                raise ValueError(
                    "Complex text requires a precise paragraph/run locator; whole replacement would discard formatting or fields"
                )
            if "\n" in text:
                raise ValueError("Whole-target replacement must remain a single paragraph")
            paragraph = frame.paragraphs[0]
            run = paragraph.runs[0] if paragraph.runs else None
            previous = frame.text
        if change.get("expected_text_sha256") != _hash(previous):
            raise ValueError("Stale text: expected_text_sha256 does not match the selected target")
        if run is None:
            run = paragraph.add_run()
        font_size = run.font.size or paragraph.font.size
        run.text = text
        if _plain_frame(frame) and font_size is not None:
            _check_text_frame(width, height)
        changed_parts[str(slide.part.partname).lstrip("/")] = slide.part
    # Recheck the source before output creation. Publication is the caller's job.
    if source.read_bytes() != original:
        raise ValueError("Source changed while preparing edits")
    with ZipFile(io.BytesIO(original)) as source_zip, ZipFile(output, "w") as target_zip:
        for member in source_zip.infolist():
            payload = (
                changed_parts[member.filename].blob
                if member.filename in changed_parts
                else source_zip.read(member)
            )
            target_zip.writestr(member, payload)
        target_zip.comment = source_zip.comment
    result = inspect(output)
    result.update(
        status="edited",
        edits_applied=len(edits),
        edited_slides=sorted({target[0] for target in targets}),
        changed_package_parts=sorted(changed_parts),
        preservation="Unchanged ZIP member payloads copied verbatim; selected slide XML reserialized",
    )
    return result
