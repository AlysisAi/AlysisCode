"""Author and reopen files delivered by the Owls turn stream."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import islice
from pathlib import Path, PureWindowsPath
from unicodedata import category
from uuid import uuid4

from .bots.owl_data import payment_numbers
from .cancellation import CooperativeCancellationError
from .ide.protocol import redact_secrets

MAX_BYTES = 25 * 1024 * 1024
MAX_SHEETS = 12
MAX_ROWS = 20
MAX_COLS = 8
MAX_PREVIEW_CELL = 120
MAX_PREVIEW_JSON = 60_000
_NAME = re.compile(r'[^<>:"/\\|?*\x00-\x1f\x7f]{1,140}')
_CREDENTIAL_HEADER = re.compile(
    r"(?i)\b(?:passwords?|passcodes?|api[ _-]?keys?|access[ _-]?tokens?|"
    r"credit[ _-]?card|card[ _-]?(?:number|no\.?))\b"
)
_CREDENTIAL_VALUE = re.compile(
    r"""(?i)\b(?:password|passcode|api[ _-]?key|access[ _-]?token)["']?\s*(?::|=|\|)\s*\S+"""
)
_TEXT_FORMATS = {
    ".txt": ("file", "text/plain"),
    ".md": ("doc", "text/markdown"),
    ".py": ("code", "text/x-python"),
    ".js": ("code", "text/javascript"),
    ".ts": ("code", "text/plain"),
    ".json": ("code", "application/json"),
    ".sql": ("code", "application/sql"),
    ".css": ("code", "text/css"),
    ".html": ("code", "text/html"),
    ".xml": ("code", "application/xml"),
    **dict.fromkeys(
        (
            ".c",
            ".cpp",
            ".cs",
            ".go",
            ".h",
            ".java",
            ".ps1",
            ".rb",
            ".rs",
            ".sh",
            ".toml",
            ".yaml",
            ".yml",
        ),
        ("code", "text/plain"),
    ),
}


class OutputError(ValueError):
    """A plain explanation safe to give to the model and the user."""


class OutputVerificationError(OutputError):
    """The staged file couldn't be reopened and checked, including the rewrite."""


def safe_content(value: str) -> str:
    if (
        redact_secrets(value) != value
        or _CREDENTIAL_VALUE.search(value)
        or any(payment_numbers(value, include_repeated=True))
    ):
        raise OutputError("The file contains private credentials or payment details.")
    return value


def safe_columns(headings: list[str]) -> None:
    if any(_CREDENTIAL_HEADER.search(value) for value in headings):
        raise OutputError("Remove private credential or payment columns before creating the file.")


def safe_name(name: object) -> str:
    if (
        not isinstance(name, str)
        or not _NAME.fullmatch(name)
        or len(name.encode("utf-8", errors="replace")) > 180
        or name.endswith((".", " "))
        or name.startswith(".")
        or PureWindowsPath(name).is_reserved()
    ):
        raise OutputError("Choose a plain file name with a supported extension.")
    return safe_content(name)


def numbered_name(name: str, index: int) -> str:
    requested = Path(name)
    tail = f"-{index}{requested.suffix}"
    stem = requested.stem[: 140 - len(tail)]
    while len((stem + tail).encode("utf-8")) > 180:
        stem = stem[:-1]
    return stem + tail


def _currency_symbol(number_format: str) -> str | None:
    match = re.fullmatch(r'#,##0\.00 "([^"]{1,8})"', number_format)
    if match and all(char.isalpha() or category(char) == "Sc" for char in match[1]):
        return match[1]
    return None


def _display_cell(value: object, number_format: str = "") -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return (
            value.date().isoformat()
            if value == datetime.combine(value.date(), datetime.min.time())
            else value.isoformat()
        )
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        from .office.charts import format_number

        if number_format in {"0", "0.00", "0%", "#,##0", "#,##0.00"}:
            return format_number(value, number_format)
        currency = _currency_symbol(number_format)
        if currency:
            return f"{value:,.2f} {currency}"
    return str(value)[:MAX_PREVIEW_CELL]


def _sheet_preview(name: str, rows: list[list[str]], total: int) -> dict:
    header, *body = rows
    return {"sheetName": name, "columns": header, "rows": body, "rowCount": total}


def _table_preview(sheets: list[dict]) -> dict:
    limit = MAX_PREVIEW_CELL
    while True:
        bounded = [
            {
                **sheet,
                "columns": [cell[:limit] for cell in sheet["columns"]],
                "rows": [[cell[:limit] for cell in row] for row in sheet["rows"]],
            }
            for sheet in sheets
        ]
        text = json.dumps({"sheets": bounded}, ensure_ascii=False, separators=(",", ":"))
        if len(text.encode("utf-8")) <= MAX_PREVIEW_JSON:
            return {"rowCount": sheets[0]["rowCount"], "text": text}
        limit //= 2


def _rows(raw: object, *, spreadsheet: bool, checkpoint: Callable[[], None]) -> list[list]:
    if not isinstance(raw, list) or not raw or len(raw) > 100_001:
        raise OutputError("Provide a header and up to 100,000 data rows.")
    width = len(raw[0]) if isinstance(raw[0], list) else 0
    if not 0 < width <= 256:
        raise OutputError("Provide between 1 and 256 columns.")
    prepared = []
    for index, row in enumerate(raw):
        if index % 512 == 0:
            checkpoint()
        if not isinstance(row, list) or len(row) != width:
            raise OutputError("Give each row the same number of columns as the header.")
        cells = []
        for value in row:
            if isinstance(value, str):
                safe_content(value)
                if len(value) > 32_767 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
                    raise OutputError("A cell contains unsupported text.")
                if not spreadsheet and value.lstrip().startswith(("=", "+", "-", "@")):
                    value = "'" + value
            elif type(value) is int or type(value) is float:
                if not math.isfinite(value) or abs(value) >= 1e15:
                    raise OutputError("A number exceeds the spreadsheet's supported precision.")
                safe_content(str(value))
            elif value is not None and type(value) is not bool:
                raise OutputError("Use text, numbers, booleans or blanks in cells.")
            cells.append(value)
        prepared.append(cells)
    if any(not isinstance(value, str) or not value.strip() for value in raw[0]):
        raise OutputError("Give every column a text heading.")
    safe_columns(raw[0])
    return prepared


def _workbook(
    spec: dict, checkpoint: Callable[[], None]
) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    sheets = spec.get("sheets")
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise OutputError(f"Provide between 1 and {MAX_SHEETS} sheets.")
    prepared = []
    names = set()
    for sheet in sheets:
        checkpoint()
        if not isinstance(sheet, dict):
            raise OutputError("Provide a name and rows for each sheet.")
        name = sheet.get("name")
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > 31
            or re.search(r"[\\/*?:\[\]\x00-\x1f]", name)
            or name.casefold() in names
        ):
            raise OutputError("Use distinct sheet names with at most 31 characters.")
        safe_content(name)
        names.add(name.casefold())
        rows = _rows(sheet.get("rows"), spreadsheet=True, checkpoint=checkpoint)
        formats = sheet.get("formats", {})
        if not isinstance(formats, dict) or set(formats) - set(rows[0]):
            raise OutputError("Match each column format to a column heading.")
        converted = []
        for header, column in (
            zip(rows[0], zip(*rows[1:], strict=True), strict=True) if len(rows) > 1 else []
        ):
            fmt = formats.get(header, "General")
            if not isinstance(fmt, str) or not (
                fmt in {"General", "0", "0.00", "0%", "#,##0", "#,##0.00", "yyyy-mm-dd"}
                or _currency_symbol(fmt)
            ):
                raise OutputError("Choose a number, currency or ISO date format.")
            values = list(column)
            if fmt == "yyyy-mm-dd":
                try:
                    values = [
                        None if value is None else date.fromisoformat(value) for value in values
                    ]
                except (ValueError, TypeError) as exc:
                    raise OutputError("Date cells must contain ISO dates.") from exc
            elif fmt != "General" and any(
                value is not None and type(value) not in (int, float) for value in values
            ):
                raise OutputError("Use numbers for formatted numeric columns.")
            converted.append((fmt, values))
        prepared.append((name, rows[0], converted, len(rows)))

    def write(path: Path) -> None:
        book = Workbook()
        book.remove(book.active)
        try:
            for name, headers, columns, count in prepared:
                sheet = book.create_sheet(name)
                sheet.freeze_panes = "A2"
                for col, header in enumerate(headers, 1):
                    cell = sheet.cell(1, col, header)
                    cell.data_type = "s"
                    cell.font = Font(bold=True)
                    width = len(header)
                    if count > 1:
                        fmt, values = columns[col - 1]
                        for index, value in enumerate(values, 2):
                            if index % 512 == 0:
                                checkpoint()
                            cell = sheet.cell(index, col)
                            cell.value = "" if value is None else value
                            if value is None or isinstance(value, str):
                                cell.data_type = "s"
                            cell.number_format = fmt
                            width = max(width, len(_display_cell(value, fmt)))
                    sheet.column_dimensions[get_column_letter(col)].width = min(
                        60, max(10, width + 2)
                    )
            book.save(path)
        finally:
            book.close()

    def verify(path: Path) -> dict:
        # This writer stores values only. A formula, even with a matching
        # cached result, would change the file when it opens.
        book = load_workbook(path, read_only=False, data_only=False, keep_links=False)
        try:
            if book.sheetnames != [sheet[0] for sheet in prepared]:
                raise OutputError("The workbook's sheet names didn't match.")
            previews = []
            for name, headers, columns, count in prepared:
                sheet = book[name]
                if (
                    sheet.max_row != count
                    or sheet.max_column != len(headers)
                    or sheet.freeze_panes != "A2"
                    or [cell.value for cell in sheet[1] if cell.data_type == "s"] != headers
                    or not all(cell.font.bold for cell in sheet[1])
                ):
                    raise OutputError("The workbook's rows, columns or headers didn't match.")
                for column, (fmt, values) in enumerate(columns, 1):
                    for row, expected in enumerate(values, 2):
                        if row % 512 == 0:
                            checkpoint()
                        cell = sheet.cell(row, column)
                        actual = cell.value
                        if isinstance(expected, date) and isinstance(actual, datetime):
                            expected = datetime.combine(expected, datetime.min.time())
                        if actual is None and expected == "":
                            expected = None
                        if type(expected) is float:
                            matches = type(actual) in (int, float) and math.isclose(
                                actual, expected, rel_tol=1e-14
                            )
                        else:
                            matches = type(actual) is type(expected) and actual == expected
                        if not matches or cell.data_type in {"f", "e"} or cell.number_format != fmt:
                            raise OutputError("A saved workbook cell didn't match.")
                preview_rows = [
                    [_display_cell(cell.value, cell.number_format) for cell in row]
                    for row in sheet.iter_rows(
                        min_row=1,
                        max_row=min(count, MAX_ROWS + 1),
                        max_col=min(len(headers), MAX_COLS),
                    )
                ]
                previews.append(_sheet_preview(name, preview_rows, count - 1))
            return _table_preview(previews)
        finally:
            book.close()

    return write, verify


def _csv_file(
    spec: dict, stem: str, checkpoint: Callable[[], None]
) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    cells = _rows(spec.get("rows"), spreadsheet=False, checkpoint=checkpoint)
    rows = [["" if cell is None else str(cell) for cell in row] for row in cells]

    def write(path: Path) -> None:
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            for start in range(0, len(rows), 512):
                checkpoint()
                writer.writerows(rows[start : start + 512])

    def verify(path: Path) -> dict:
        with path.open(newline="", encoding="utf-8-sig") as file:
            if list(csv.reader(file, strict=True)) != rows:
                raise OutputError("The saved CSV rows didn't match.")
        preview = [
            [cell[:MAX_PREVIEW_CELL] for cell in row[:MAX_COLS]] for row in rows[: MAX_ROWS + 1]
        ]
        return _table_preview([_sheet_preview(stem, preview, len(rows) - 1)])

    return write, verify


def _plain_preview(lines: Iterable[str]) -> dict:
    return {"text": "\n".join(line[:300] for line in islice(lines, 20))}


def _text_content(spec: dict) -> str:
    text = spec.get("text")
    if not isinstance(text, str) or not text.strip():
        raise OutputError("Provide the document text.")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise OutputError("The file is larger than 25 MB.")
    return safe_content(text)


def _text_file(spec: dict, suffix: str) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    text = _text_content(spec)
    if suffix == ".json":

        def reject_nonfinite(_: str) -> None:
            raise OutputError("Use finite numbers in JSON.")

        try:
            json.loads(text, parse_constant=reject_nonfinite)
        except json.JSONDecodeError as exc:
            raise OutputError("Provide valid JSON without surrounding formatting.") from exc

    def write(path: Path) -> None:
        path.write_bytes(text.encode("utf-8"))

    def verify(path: Path) -> dict:
        if path.read_bytes().decode("utf-8") != text:
            raise OutputError("The saved text didn't match.")
        return _plain_preview(text.splitlines())

    return write, verify


def _poster(image) -> str:
    with image.convert("RGB") as preview:
        preview.thumbnail((340, 340))
        buffer = io.BytesIO()
        preview.save(buffer, format="JPEG", quality=63)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return "data:image/jpeg;base64," + encoded if len(encoded) < 38_000 else ""


def _image(source: bytes, suffix: str) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    from PIL import Image, UnidentifiedImageError

    format_name = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}[suffix]
    try:
        with Image.open(io.BytesIO(source), formats=["PNG", "JPEG", "WEBP"]) as original:
            width, height = original.size
            if width * height > 24_000_000:
                raise OutputError("The image is too large to open here.")
            with original.convert("RGB" if suffix in {".jpg", ".jpeg"} else "RGBA") as clean:
                clean.info.clear()
                buffer = io.BytesIO()
                clean.save(buffer, format=format_name)
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as exc:
        raise OutputError("The image didn't open as a readable picture.") from exc

    def write(path: Path) -> None:
        path.write_bytes(buffer.getvalue())

    def verify(path: Path) -> dict:
        with Image.open(path, formats=[format_name]) as saved:
            saved.load()
            if saved.size != (width, height):
                raise OutputError("The saved image dimensions didn't match.")
            return {"width": width, "height": height, "text": _poster(saved)}

    return write, verify


@dataclass(frozen=True)
class _WordLine:
    runs: list[tuple[str, bool]]
    style: str = "Normal"

    @property
    def text(self) -> str:
        return "".join(value for value, _ in self.runs)


def _word_line(parser, text: str, *, header: bool = False, style: str = "Normal") -> _WordLine:
    literal = _WordLine([(text, header)] if text else [], style)
    if "**" not in text and "__" not in text:
        return literal
    # Only interpret strong spans when the parser can account for the entire source
    # verbatim. Keep escapes, links, code and other unsupported markup literal.
    runs = []
    source = []
    depth = 0
    for token in parser.parseInline(text)[0].children:
        if token.type in ("strong_open", "strong_close"):
            depth += token.nesting
            source.append(token.markup)
        elif token.type in ("text", "code_inline"):
            value = token.content
            if token.type == "code_inline":
                value = token.markup + value + token.markup
            source.append(value)
            if value:
                runs.append((value, header or depth > 0))
        else:
            return literal
    if "".join(source) != text:
        return literal
    line = _WordLine(runs, style)
    safe_content(line.text)
    return line


def _word_blocks(text: str) -> list[_WordLine | list[list[_WordLine]]]:
    """Style top-level headings, simple strong spans and rectangular pipe tables."""
    from markdown_it import MarkdownIt
    from markdown_it.rules_block.table import escapedSplit

    from .office.word import MAX_PARAGRAPHS, table_width

    lines = text.splitlines()
    parser = MarkdownIt("commonmark", {"html": False}).enable("table")

    def cells(line: str) -> list[str]:
        values = escapedSplit(line.strip())
        if values and not values[0]:
            values.pop(0)
        if values and not values[-1]:
            values.pop()
        return [safe_content(v.strip()) for v in values]

    blocks = []
    cursor = cell_count = 0
    tokens = parser.parse("\n".join(lines))
    for index, token in enumerate(tokens):
        if not token.map:
            continue
        heading = token.type == "heading_open" and token.markup.startswith("#")
        code = token.type in ("code_block", "fence")
        table_start = token.type == "table_open"
        if not code and (token.level or not (heading or table_start)):
            continue
        start, end = token.map
        blocks.extend(_word_line(parser, line) for line in lines[cursor:start])
        cursor = end
        if code:
            blocks.extend(_WordLine([(line, False)] if line else []) for line in lines[start:end])
            continue
        if heading:
            style = f"Heading {len(token.markup)}"
            blocks.append(_word_line(parser, tokens[index + 1].content, style=style))
            continue
        rows = [cells(lines[start])]
        # Markdown pads short rows and silently drops surplus cells. Use the parser's
        # own splitter on the source, preserving subsequent prose and ragged rows.
        stop = start + 2
        while stop < end and "|" in lines[stop]:
            row = cells(lines[stop])
            if len(row) != len(rows[0]):
                break
            rows.append(row)
            stop += 1
        try:
            cell_count += table_width(rows) * len(rows)
        except ValueError as exc:
            raise OutputError(str(exc)) from exc
        if cell_count > MAX_PARAGRAPHS:
            raise OutputError("Split the document into smaller tables.")
        table = [
            [_word_line(parser, value, header=i == 0) for value in row]
            for i, row in enumerate(rows)
        ]
        safe_columns([cell.text for cell in table[0]])
        blocks.append(table)
        cursor = stop
    blocks.extend(_word_line(parser, line) for line in lines[cursor:])
    return blocks


def _document(spec: dict, suffix: str) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    text = _text_content(spec)
    if suffix == ".docx":
        from docx import Document
        from docx.table import Table

        from .office.word import add_table

        blocks = _word_blocks(text)

        def fill(paragraph, line: _WordLine) -> None:
            for value, bold in line.runs:
                run = paragraph.add_run(value)
                if bold:
                    run.bold = True

        def write(path: Path) -> None:
            doc = Document()
            for block in blocks:
                if isinstance(block, _WordLine):
                    fill(
                        doc.add_paragraph(style=None if block.style == "Normal" else block.style),
                        block,
                    )
                else:
                    table = add_table(doc, [[cell.text for cell in row] for row in block])
                    for row, values in zip(table.rows, block, strict=True):
                        for cell, value in zip(row.cells, values, strict=True):
                            fill(cell.paragraphs[0], value)
            doc.save(path)

        def read(paragraph) -> _WordLine:
            return _WordLine(
                [(run.text, bool(run.bold)) for run in paragraph.runs if run.text],
                paragraph.style.name,
            )

        def verify(path: Path) -> dict:
            reopened = []
            for block in Document(path).iter_inner_content():
                if isinstance(block, Table):
                    reopened.append(
                        [
                            [read(c.paragraphs[0]) for c in row.cells if len(c.paragraphs) == 1]
                            for row in block.rows
                        ]
                    )
                else:
                    reopened.append(read(block))
            if reopened != blocks:
                raise OutputError("The saved document didn't match.")

            def lines():
                for block in reopened:
                    if isinstance(block, _WordLine):
                        yield block.text
                    else:
                        for row in block:
                            yield "\t".join(cell.text for cell in row)

            return _plain_preview(lines())

        return write, verify

    from .documents.__main__ import _make_pdf

    def write(path: Path) -> None:
        _make_pdf(text, path, path.stem)

    def verify(path: Path) -> dict:
        import pypdfium2

        with closing(pypdfium2.PdfDocument(path)) as pdf:
            if not len(pdf):
                raise OutputError("The PDF has no readable pages.")
            # The generated page number sits below the body at y=30. It
            # cannot establish that the requested content was rendered.
            for index in range(len(pdf)):
                with closing(pdf[index]) as page, closing(page.get_textpage()) as page_text:
                    if not page_text.get_text_bounded(bottom=45).strip():
                        raise OutputError(f"The PDF has no readable text on page {index + 1}.")
            with closing(pdf[0]) as page:
                preview = {"pageCount": len(pdf)}
                try:
                    with (
                        closing(page.render(scale=0.6)) as bitmap,
                        closing(bitmap.to_pil()) as image,
                    ):
                        preview["text"] = _poster(image)
                except pypdfium2.PdfiumError:
                    # The verified document can still open without a rendered thumbnail.
                    return preview
                return preview

    return write, verify


def output_format(suffix: str, *, image: bool = False) -> tuple[str, str]:
    if suffix == ".xlsx":
        return "sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    if suffix == ".csv":
        return "sheet", "text/csv"
    if suffix == ".docx":
        return "doc", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if suffix == ".pdf":
        return "pdf", "application/pdf"
    if image and suffix in {".png", ".jpg", ".jpeg", ".webp"}:
        return "image", "image/" + ("jpeg" if suffix == ".jpg" else suffix[1:])
    if suffix in _TEXT_FORMATS:
        return _TEXT_FORMATS[suffix]
    raise OutputError("Choose a spreadsheet, document or supported text file.")


def create_output(
    root: Path,
    owl_id: str,
    spec: dict,
    *,
    image: bytes | None = None,
    checkpoint: Callable[[], None] = lambda: None,
    confirm_replace: Callable[[str], bool] | None = None,
) -> dict:
    """Publish a verified file atomically without replacing an existing name."""
    checkpoint()
    name = safe_name(spec.get("name"))
    requested = Path(name)
    suffix = requested.suffix.lower()
    summary = spec.get("summary")
    if (
        not isinstance(summary, str)
        or not summary.strip()
        or len(summary) > 300
        or any(char in summary for char in "\r\n")
    ):
        raise OutputError("Give the file a short, one-line summary.")
    safe_content(summary)
    kind, mime = output_format(suffix, image=bool(image))
    if suffix == ".xlsx":
        write, verify = _workbook(spec, checkpoint)
    elif suffix == ".csv":
        write, verify = _csv_file(spec, requested.stem, checkpoint)
    elif suffix in {".docx", ".pdf"}:
        write, verify = _document(spec, suffix)
    elif image and kind == "image":
        write, verify = _image(image, suffix)
    else:
        write, verify = _text_file(spec, suffix)

    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}", owl_id)
        or owl_id.endswith(".")
        or PureWindowsPath(owl_id).is_reserved()
    ):
        raise OutputError("I couldn't find this owl's output folder.")
    relative_folder = Path(owl_id) / datetime.now(UTC).date().isoformat()
    folder = root / relative_folder
    if folder.resolve() != root.resolve() / relative_folder:
        raise OutputError("I couldn't use this owl's output folder.")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=folder, prefix=".writing-", ignore_cleanup_errors=True
    ) as staging:
        path = Path(staging) / name
        for attempt in range(2):
            checkpoint()
            write(path)
            size = path.stat().st_size
            if size > MAX_BYTES:
                raise OutputError("The file is larger than 25 MB.")
            try:
                preview = verify(path)
            except CooperativeCancellationError:
                raise
            except Exception as exc:
                if attempt:
                    raise OutputVerificationError(
                        "The saved file didn't pass its checks after two attempts."
                    ) from exc
            else:
                break
        with path.open("rb") as saved:
            digest = hashlib.file_digest(saved, "sha256").hexdigest()
        actual = folder / name
        replacing = spec.get("replace") is True
        if replacing:
            try:
                before = actual.lstat()
            except FileNotFoundError:
                before = None
            if before is not None:
                if not stat.S_ISREG(before.st_mode):
                    raise OutputError("I can't replace that entry. Choose a new name.")
                if not confirm_replace or not confirm_replace(name):
                    raise OutputError("The replacement wasn't approved.")
                checkpoint()
                after = actual.lstat()
                if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (
                    after.st_dev,
                    after.st_ino,
                    after.st_mtime_ns,
                    after.st_size,
                ):
                    raise OutputError("The original changed during review. Choose a new name.")
                os.replace(path, actual)
                final_name = name
            else:
                checkpoint()
                os.link(path, actual)
                final_name = name
        else:
            for index in range(1, 10_001):
                final_name = name if index == 1 else numbered_name(name, index)
                checkpoint()
                try:
                    os.link(path, folder / final_name)
                except FileExistsError:
                    continue
                break
            else:
                raise OutputError("I couldn't find an unused name for the file.")
    if final_name != name:
        summary = f"{summary.rstrip('.')} · Saved as {final_name} because {name} already exists."
    return {
        "artifactId": f"{uuid4().hex}.{digest}",
        "name": final_name,
        "mime": mime,
        "kind": kind,
        "sizeBytes": size,
        "path": (relative_folder / final_name).as_posix(),
        "summary": summary,
        "verified": True,
        "preview": preview,
    }
