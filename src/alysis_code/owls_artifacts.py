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
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from copy import copy
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dt_time
from itertools import groupby, islice
from pathlib import Path, PureWindowsPath
from typing import NamedTuple, TextIO
from uuid import uuid4

from .atomic_io import replace_file
from .bots.owl_data import payment_numbers
from .calendar_files import ready_to_open, unfolded
from .cancellation import CooperativeCancellationError
from .ide.protocol import _env_secret_values, secret_text_redactor
from .markdown_text import LINE_BREAK, with_bare_links, with_cjk_emphasis, with_line_breaks
from .private_text import holds_private_text

MAX_BYTES = 25 * 1024 * 1024
_WIDEST_COLUMN = 60
MAX_SHEETS = 12
MAX_ROWS = 20
MAX_COLS = 8
MAX_PREVIEW_CELL = 120
MAX_PREVIEW_JSON = 60_000
MAX_CHARTS = 20
MAX_CHART_POINTS = 1000
_NAME = re.compile(r'[^<>:"/\\|?*\x00-\x1f\x7f]{1,140}')
# "+49 30 1234", "-12,50 €" or a lone dash: nothing a spreadsheet could run, and an address book or
# a shop takes an apostrophe before it as part of the number.
_HARMLESS_SIGN = re.compile(r"-+|[+-][\d\s().,%€$£¥₺₽₹]*")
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
    # An event, a contact or subtitles, which calendar, address-book and video apps open.
    ".ics": ("file", "text/calendar"),
    ".vcf": ("file", "text/vcard"),
    ".srt": ("file", "application/x-subrip"),
    ".py": ("code", "text/x-python"),
    ".js": ("code", "text/javascript"),
    ".ts": ("code", "text/plain"),
    ".json": ("code", "application/json"),
    ".sql": ("code", "application/sql"),
    ".css": ("code", "text/css"),
    ".html": ("code", "text/html"),
    ".xml": ("code", "application/xml"),
    ".svg": ("code", "image/svg+xml"),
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


def content_check(*, program: bool = False) -> Callable[[str], str]:
    """Refuse private details in the many texts of one file. The secrets to look for are read
    once: reading them for each cell takes most of the time a long table needs.

    What a person reads can speak of a password or share a link. A program sets values in ways
    that don't read as a sentence, so nothing in one may look like a password."""
    if program:
        redact = secret_text_redactor()

        def private(value: str) -> bool:
            return redact(value) != value or bool(_CREDENTIAL_VALUE.search(value))
    else:
        secrets = _env_secret_values()

        def private(value: str) -> bool:
            return holds_private_text(value, secrets=secrets)

    def check(value: str) -> str:
        if private(value) or any(payment_numbers(value, include_repeated=True)):
            raise OutputError("The file contains private credentials or payment details.")
        return value

    return check


def safe_content(value: str, *, program: bool = False) -> str:
    return content_check(program=program)(value)


def safe_columns(headings: list[str]) -> None:
    if any(_CREDENTIAL_HEADER.search(value) for value in headings):
        raise OutputError("Remove private credential or payment columns before creating the file.")


def safe_name(name: object) -> str:
    if isinstance(name, str) and (len(name) > 140 or len(name.encode("utf-8", "replace")) > 180):
        raise OutputError("That file name is too long. Choose a shorter one.")
    if (
        not isinstance(name, str)
        or not _NAME.fullmatch(name)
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


def _date_parts(number_format: str) -> tuple[str, list[str]] | None:
    """The separator and the parts of a format such as dd.mm.yyyy or m/d/yy."""
    match = re.fullmatch(r"([dmy]+)([-./])([dmy]+)\2([dmy]+)", number_format)
    parts = [match[1], match[3], match[4]] if match else []
    if not match or sorted(part[0] for part in parts) != ["d", "m", "y"]:
        return None
    known = {"d", "dd", "m", "mm", "yy", "yyyy"}
    return (match[2], parts) if known.issuperset(parts) else None


def _written_date(value: object, number_format: str) -> date:
    """A date written as ISO or the way its own format shows it."""
    try:
        return date.fromisoformat(value)
    except ValueError:
        separator, parts = _date_parts(number_format)
        codes = {"d": "%d", "m": "%m", "yy": "%y", "yyyy": "%Y"}
        pattern = separator.join(codes.get(part) or codes[part[0]] for part in parts)
        return datetime.strptime(value, pattern).date()


def _shown_date(day: date, number_format: str) -> str:
    if number_format == "mm-dd-yy":  # Excel's own code for the short date of each PC's language.
        number_format = ""
    separator, parts = _date_parts(number_format) or ("-", ["yyyy", "mm", "dd"])
    number = {"d": day.day, "m": day.month, "y": day.year}
    return separator.join(
        f"{day.year % 100:02}" if part == "yy" else f"{number[part[0]]:0{len(part)}}"
        for part in parts
    )


def _sheet_format(number_format: object) -> str | None:
    """The format as the file saves it, or None for one it can't hold. A unit or a currency may
    stand without its quotes, or the way Excel and LibreOffice write it (\\ and [$€-407])."""
    from .office.charts import NUMBER_FORMAT

    if not isinstance(number_format, str):
        return None
    if number_format in ("General", "@"):
        return "General"
    if _date_parts(number_format.lower()):
        return number_format.lower()
    plain = re.sub(r"\[\$([^\]\-]+)(?:-[0-9A-Fa-f]+)?\]", r'"\1"', number_format)
    plain = re.sub(r"\\(.)", r'"\1"', plain)
    if not re.search(r"[\[\]\\;@*_?]", re.sub(r'"[^"]*"', "", plain)):
        plain = re.sub(
            r'("[^"]*")|([^\s\d#.,%$+\-()/:"]+)',
            lambda part: part[1] or f'"{part[2]}"',
            plain,
        )
    return plain if NUMBER_FORMAT.fullmatch(plain) or _PADDED.fullmatch(plain) else None


def _cell_formats(formats: object, rows: list) -> list[list[str]]:
    """Each column's formats from the second row down. A format is for a heading's whole column, or
    for the cells a range such as C8 or B2:B9 names, which win."""
    from openpyxl.utils import range_boundaries

    columns = [["General"] * (len(rows) - 1) for _ in rows[0]]
    if not isinstance(formats, dict):
        raise OutputError("Give formats as an object of headings and their formats.")
    for key, asked in sorted(formats.items(), key=lambda item: item[0] not in rows[0]):
        number_format = _sheet_format(asked)
        if number_format is None:
            raise OutputError(
                f"{key!r} can't have the format {asked!r}. Use General, 0 or #,##0 with optional "
                'decimals, % and a unit or currency in quotes (0.0%, #,##0.00 "€", 0 "km"), 0000 '
                "for codes with leading zeros, or a date such as yyyy-mm-dd or dd.mm.yyyy."
            )
        if key in rows[0]:
            chosen = [
                column for heading, column in zip(rows[0], columns, strict=True) if heading == key
            ]
            top, bottom = 2, len(rows)
        else:
            try:
                left, top, right, bottom = range_boundaries(key if ":" in key else f"{key}:{key}")
            except (TypeError, ValueError):
                left = 0
            if not left or right > len(rows[0]) or (bottom or 1) > len(rows):
                raise OutputError(
                    f"{key!r} is neither a heading nor cells of this sheet. Give each format by "
                    "its column's exact heading, or by cells that differ from it, such as "
                    + json.dumps({str(rows[0][-1]): "#,##0.00", "B9": "0"}, ensure_ascii=False)
                    + "."
                )
            chosen = columns[left - 1 : right]
            top, bottom = max(top or 2, 2), bottom or len(rows)
        for column in chosen:
            column[top - 2 : bottom - 1] = [number_format] * max(0, bottom - top + 1)
    return columns


def _formats_read(headings: list, seen: list[tuple[int, int, str, object]]) -> dict[str, str]:
    """What _cell_formats takes to give a saved sheet's cells the formats they have."""
    from openpyxl.utils import get_column_letter

    formats: dict[str, str] = {}
    differing: dict[str, str] = {}
    for column, heading in enumerate(headings):
        runs: list[list] = []
        counts: Counter[str] = Counter()
        for at, row, number_format, value in seen:
            if at != column or value is None or _is_label(value):
                continue
            # Text with digits in it is no number or date, whatever its cell's format.
            is_text = isinstance(value, str) and not value.startswith("=")
            number_format = "General" if is_text else _sheet_format(number_format) or "General"
            counts[number_format] += 1
            if runs and runs[-1][0] == number_format:
                runs[-1][2] = row
            else:
                runs.append([number_format, row, row])
        usual = counts.most_common(1)[0][0] if counts else "General"
        if usual != "General":
            formats[str(heading)] = usual
        letter = get_column_letter(column + 1)
        for number_format, first, last in runs:
            if number_format != usual:
                cells = f"{letter}{first}" + (f":{letter}{last}" if last != first else "")
                differing[cells] = number_format
    return formats | differing if len(differing) <= 40 else formats


def _is_label(value: object) -> bool:
    """Words in a column of dates or numbers, such as the name of a total's row."""
    return isinstance(value, str) and not any(char.isdigit() for char in value)


def _display_cell(value: object, number_format: str = "") -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return (
            _shown_date(value, number_format)
            if value == datetime.combine(value.date(), datetime.min.time())
            else value.isoformat()
        )
    if isinstance(value, date):
        return _shown_date(value, number_format)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        from .office.charts import NUMBER_FORMAT, format_number

        if NUMBER_FORMAT.fullmatch(number_format):
            return format_number(value, number_format)
        if _PADDED.fullmatch(number_format):
            digits = format_number(abs(value), "0")
            return f"{'-' if value < 0 else ''}{digits.zfill(len(number_format))}"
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


@dataclass(frozen=True)
class _Formula:
    """A cell Excel calculates, as the file stores it, with its result where it can be told."""

    text: str
    result: object = None

    def shown(self) -> object:
        return self.text if self.result is None else self.result


def _formula(value: dict, check: Callable[[str], str]) -> _Formula:
    from .office import request_spelling, sheets

    text = value.get("formula")
    if set(value) != {"formula"} or not isinstance(text, str):
        raise OutputError('Give a calculated cell as {"formula": "=SUM(B2:B9)"}.')
    text = request_spelling.formula(text)
    check(text)
    try:
        return _Formula(sheets._stored_formula(sheets._formula(text.strip())))
    except ValueError as exc:
        raise OutputError(f"{text[:80]} can't be saved as a formula: {exc}") from None


def _only_calculates(formula: str) -> bool:
    """Whether a formula works something out from cells, with functions that reach nothing else."""
    from openpyxl.formula import Tokenizer

    from .office.preserved_cells import _SAFE_FUNCTIONS

    tokens = Tokenizer(formula).items
    functions = [t.value[:-1].upper() for t in tokens if t.type == "FUNC" and t.subtype == "OPEN"]
    return (
        any(t.subtype == "RANGE" for t in tokens)
        and bool(functions or any(t.type == "OPERATOR-INFIX" for t in tokens))
        and _SAFE_FUNCTIONS.issuperset(functions)
    )


def _sheet_text(value: str) -> str | _Formula:
    """Text as the cell keeps it. A sum written as text is a formula. For any other formula it has
    to be said which of the two is meant, as the text may come from someone else's file."""
    from .office import sheets

    if value.startswith("'="):
        return value[1:]
    if value.startswith("="):
        try:
            sheets._formula(value)
        except ValueError:
            return value
        if _only_calculates(value):
            return _Formula(sheets._stored_formula(value))
        shown = json.dumps({"formula": value[:80]}, ensure_ascii=False)
        raise OutputError(
            f"For a cell that Excel calculates, pass {shown} in place of the text. To show the "
            "formula itself as text, start the text with an apostrophe: '="
        )
    return value


def _rows(raw: object, *, spreadsheet: bool, checkpoint: Callable[[], None]) -> list[list]:
    if not isinstance(raw, list) or not raw or len(raw) > 100_001:
        raise OutputError("Provide a header and up to 100,000 data rows.")
    width = len(raw[0]) if isinstance(raw[0], list) else 0
    if not 0 < width <= 256:
        raise OutputError("Provide between 1 and 256 columns.")
    prepared = []
    check = content_check()
    for index, row in enumerate(raw):
        if index % 512 == 0:
            checkpoint()
        if not isinstance(row, list) or len(row) != width:
            raise OutputError("Give each row the same number of columns as the header.")
        cells = []
        for value in row:
            if isinstance(value, str):
                check(value)
                if len(value) > 32_767 or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value):
                    raise OutputError("A cell contains unsupported text.")
                if spreadsheet:
                    value = _sheet_text(value) if index else value
                elif value.lstrip().startswith(
                    ("=", "+", "-", "@")
                ) and not _HARMLESS_SIGN.fullmatch(value.strip()):
                    value = "'" + value
            elif spreadsheet and index and isinstance(value, dict):
                value = _formula(value, check)
            elif type(value) is int or type(value) is float:
                if not math.isfinite(value) or abs(value) >= 1e15:
                    raise OutputError("A number exceeds the spreadsheet's supported precision.")
                check(str(value))
            elif value is not None and type(value) is not bool:
                raise OutputError("Use text, numbers, booleans or blanks in cells.")
            cells.append(value)
        prepared.append(cells)
    if any(not isinstance(value, str) or not value.strip() for value in raw[0]):
        raise OutputError("Give every column a text heading.")
    safe_columns(raw[0])
    return prepared


_SHEET_FIELDS = ("name", "rows", "formats", "charts", "results")
#: Codes such as 0042, kept as numbers with their leading zeros.
_PADDED = re.compile(r"0{2,15}")
_CHART_ROWS = 18
_CHART_CM = (16, 8.5)
_EMPTY_COLUMN = 64  # pixels, Excel's own width


def _given(value: object) -> bool:
    """Whether a field asks for something (models often send unused fields empty or false)."""
    return value is not None and value is not False and value not in ("", [], {})


def _only_fields(
    item: dict,
    allowed: Iterable[str],
    where: str,
    takes: str,
    misplaced: Iterable[str] = (),
    place: str = "",
) -> None:
    """Refuse fields this file can't hold, so nothing asked for is dropped quietly. One that only
    stands in the wrong place is told its place: "can't use" would say that such a file has no
    number formats at all."""
    extra = sorted(key for key, value in item.items() if key not in allowed and _given(value))
    if wrong := [key for key in extra if key in misplaced]:
        raise OutputError(f"Give {' and '.join(wrong)} {place}")
    if extra:
        names = ", ".join(str(key)[:40] for key in extra[:5])
        raise OutputError(f"{where} can't use {names}. {takes}")


#: What a sheet takes, and models also give beside the sheets.
_IN_A_SHEET = ("rows", "rows_from", "formats", "column_formulas", "charts")


def in_their_sheets(spec: dict) -> dict:
    """The request with fields given beside the sheets put where they belong, as far as that is
    beyond doubt: with one sheet, or a format whose heading a sheet has."""
    sheets = spec.get("sheets")
    beside = {field: spec[field] for field in _IN_A_SHEET if _given(spec.get(field))}
    if (
        not beside
        or not isinstance(sheets, list)
        or not sheets
        or not all(isinstance(sheet, dict) for sheet in sheets)
    ):
        return spec
    sheets = [dict(sheet) for sheet in sheets]
    formats = beside.pop("formats", None)
    left = {}
    if len(sheets) == 1:
        for field, value in beside.items():
            if _given(sheets[0].get(field)):
                left[field] = value
            else:
                sheets[0][field] = value
    else:
        left = beside
    # The headings of a sheet that takes its rows from a file are not known yet.
    if isinstance(formats, dict) and (
        len(sheets) == 1 or not any(_given(sheet.get("rows_from")) for sheet in sheets)
    ):
        placed = set()
        for sheet in sheets:
            headings = _headings(sheet)
            own = sheet.get("formats") or {}
            mine = {k: v for k, v in formats.items() if len(sheets) == 1 or k in headings}
            if mine and isinstance(own, dict):
                sheet["formats"] = {**mine, **own}
                placed.update(mine)
        formats = {key: value for key, value in formats.items() if key not in placed}
    if formats:
        left["formats"] = formats
    kept = {key: value for key, value in spec.items() if key not in _IN_A_SHEET}
    return {**kept, **left, "sheets": sheets}


def _headings(sheet: dict) -> list:
    rows = sheet.get("rows")
    return rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], list) else []


@dataclass(frozen=True)
class _ChartData:
    """One range a chart plots: its sheet, bounds and the cells it holds."""

    sheet: str
    first: tuple[int, int]
    last: tuple[int, int]
    cells: tuple

    @property
    def reference(self) -> str:
        from openpyxl.utils import absolute_coordinate, get_column_letter, quote_sheetname

        start = f"{get_column_letter(self.first[1])}{self.first[0]}"
        end = f"{get_column_letter(self.last[1])}{self.last[0]}"
        return f"{quote_sheetname(self.sheet)}!{absolute_coordinate(f'{start}:{end}')}"


@dataclass(frozen=True)
class _ChartPlan:
    sheet: str
    anchor: str
    spec: object
    categories: _ChartData
    labels: tuple[str, ...]
    values: tuple[_ChartData, ...]


def _anchor(value: object, where: str) -> str | None:
    from openpyxl.utils.cell import coordinate_to_tuple

    if not _given(value):
        return None
    try:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,3}[1-9][0-9]{0,6}", value):
            raise ValueError
        row, column = coordinate_to_tuple(value.upper())
    except ValueError:
        raise OutputError(f"{where}: anchor must be one cell, such as E2.") from None
    if row > 1_048_576 or column > 16_384:
        raise OutputError(f"{where}: anchor must be a cell inside the sheet.")
    return value.upper()


def _chart_cells(cell_range, home: str, sheets: dict, where: str, what: str) -> _ChartData:
    """The cells of one chart range in this workbook; one row or one column of its data."""
    from openpyxl.utils import get_column_letter
    from openpyxl.utils.cell import coordinate_to_tuple

    target = sheets.get((cell_range.sheet or home).casefold())
    if target is None:
        raise OutputError(
            f"{where}: {what} {cell_range.text} names a sheet this workbook doesn't have."
        )
    name, headers, columns, count = target
    try:
        first = coordinate_to_tuple(cell_range.first)
        last = coordinate_to_tuple(cell_range.last)
    except ValueError:
        raise OutputError(f"{where}: {what} {cell_range.text} isn't a cell range.") from None
    top, bottom = sorted((first[0], last[0]))
    left, right = sorted((first[1], last[1]))
    if top != bottom and left != right:
        raise OutputError(f"{where}: {what} {cell_range.text} must be one row or one column.")
    if bottom > count or right > len(headers):
        raise OutputError(
            f"{where}: {what} {cell_range.text} reaches past the data of sheet {name!r} "
            f"(A1:{get_column_letter(len(headers))}{count})."
        )
    cells = []
    for row in range(top, bottom + 1):
        for column in range(left, right + 1):
            if row == 1:
                cells.append((row, column, headers[column - 1], "General"))
            else:
                formats, values = columns[column - 1]
                cells.append((row, column, values[row - 2], formats[row - 2]))
    if len(cells) > MAX_CHART_POINTS:
        raise OutputError(
            f"{where}: {what} {cell_range.text} has more than {MAX_CHART_POINTS} cells; group "
            "or sum the data first."
        )
    return _ChartData(name, (top, left), (bottom, right), tuple(cells))


def _plotted(data: _ChartData, where: str, what: str, *, pie: bool = False) -> tuple:
    from openpyxl.utils import get_column_letter

    numbers = []
    for row, column, value, _ in data.cells:
        cell = f"{get_column_letter(column)}{row}"
        if isinstance(value, bool) or type(value) not in (int, float):
            reason = "is the column heading" if row == 1 else "holds no number"
            raise OutputError(
                f"{where}: {what} cell {cell} {reason}; a chart plots only cells with numbers."
            )
        if pie and value < 0:
            raise OutputError(f"{where}: a pie chart's values must not be negative ({cell}).")
        numbers.append(value)
    if pie and not any(numbers):
        raise OutputError(f"{where}: a pie chart needs at least one value above zero.")
    return tuple(numbers)


def _sheet_charts(raw: object, sheet: str, earlier: int) -> list:
    """A sheet's charts in the shared chart shape, plotting cell ranges of this workbook."""
    from .office.charts import FIELDS, parse

    if not _given(raw):
        return []
    if not isinstance(raw, list):
        raise OutputError(f"Sheet {sheet!r}: charts must be a list of charts.")
    if earlier + len(raw) > MAX_CHARTS:
        raise OutputError(f"A workbook can hold at most {MAX_CHARTS} charts.")
    pending = []
    for number, item in enumerate(raw, 1):
        where = f"Sheet {sheet!r} chart {number}"
        if not isinstance(item, dict):
            raise OutputError(f"{where} must be an object.")
        fields = dict(item)
        anchor = _anchor(fields.pop("anchor", None), where)
        _only_fields(
            fields,
            FIELDS,
            where,
            "A chart takes chart (column, bar, line, pie or scatter), title, categories, "
            "series [{name, values}], x_title, y_title, number_format and anchor.",
        )
        fields = {key: value for key, value in fields.items() if key in FIELDS}
        if fields.get("type") not in (None, "chart"):
            raise OutputError(
                f"{where}: name the kind of chart with chart (column, bar, line, pie or scatter)."
            )
        try:
            chart = parse(fields, where, ranges=True)
        except ValueError as exc:
            raise OutputError(str(exc)) from None
        if chart.inline:
            raise OutputError(
                f"{where}: give categories and each series' values as cell ranges of this "
                "workbook, such as A2:A9 and B2:B9. Put the numbers in the sheet's rows first."
            )
        for text in (chart.title, chart.x_title, chart.y_title, *(s.name for s in chart.series)):
            if text:
                safe_content(text)
        pending.append((sheet, where, chart, anchor))
    return pending


def _plan_charts(pending: list, prepared: list) -> list[_ChartPlan]:
    sheets = {entry[0].casefold(): entry for entry in prepared}
    plans = []
    placed: dict[str, int] = {}
    for home, where, chart, anchor in pending:
        categories = _chart_cells(chart.categories, home, sheets, where, "categories")
        if chart.chart == "scatter":
            _plotted(categories, where, "categories")
        values = []
        for item in chart.series:
            data = _chart_cells(item.values, home, sheets, where, f"series {item.name!r} values")
            _plotted(data, where, f"series {item.name!r} values", pie=chart.chart == "pie")
            if len(data.cells) != len(categories.cells):
                raise OutputError(
                    f"{where}: series {item.name!r} has {len(data.cells)} values for "
                    f"{len(categories.cells)} categories; give one value per category."
                )
            values.append(data)
        if anchor is None:
            from openpyxl.utils import get_column_letter

            width = len(sheets[home.casefold()][1])
            index = placed.get(home, 0)
            placed[home] = index + 1
            anchor = f"{get_column_letter(width + 2)}{2 + index * _CHART_ROWS}"
        labels = tuple(
            value if isinstance(value, str) else _display_cell(value, fmt)
            for _, _, value, fmt in categories.cells
        )
        plans.append(_ChartPlan(home, anchor, chart, categories, labels, tuple(values)))
    return plans


def _add_chart(book, plan: _ChartPlan) -> None:
    from openpyxl.chart import BarChart, LineChart, PieChart, ScatterChart
    from openpyxl.chart.data_source import (
        AxDataSource,
        NumData,
        NumDataSource,
        NumFmt,
        NumRef,
        NumVal,
        StrData,
        StrRef,
        StrVal,
    )
    from openpyxl.chart.label import DataLabelList
    from openpyxl.chart.marker import Marker
    from openpyxl.chart.series import Series, SeriesLabel, XYSeries
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.drawing.colors import ColorChoice, SchemeColor
    from openpyxl.drawing.line import LineProperties

    spec = plan.spec

    def numbers(data: _ChartData) -> NumRef:
        points = [NumVal(idx=index, v=cell[2]) for index, cell in enumerate(data.cells)]
        cache = NumData(formatCode="General", ptCount=len(points), pt=points)
        return NumRef(f=data.reference, numCache=cache)

    categories = plan.categories
    if all(type(cell[2]) in (int, float) for cell in categories.cells):
        axis = AxDataSource(numRef=numbers(categories))
    else:
        points = [StrVal(idx=index, v=label) for index, label in enumerate(plan.labels)]
        cache = StrData(ptCount=len(points), pt=points)
        axis = AxDataSource(strRef=StrRef(f=categories.reference, strCache=cache))

    if spec.chart in ("column", "bar"):
        chart = BarChart()
        chart.type = "col" if spec.chart == "column" else "bar"
    elif spec.chart == "line":
        chart = LineChart()
    elif spec.chart == "pie":
        chart = PieChart()
    else:
        chart = ScatterChart()
        chart.scatterStyle = "lineMarker"
    for index, (item, data) in enumerate(zip(spec.series, plan.values, strict=True)):
        if spec.chart == "scatter":
            series = XYSeries(idx=index, order=index)
            series.xVal = axis
            series.yVal = NumDataSource(numRef=numbers(data))
            # Points only, in the theme's series colors, as Excel draws a scatter chart.
            color = ColorChoice(schemeClr=SchemeColor(val=f"accent{index % 6 + 1}"))
            series.marker = Marker(
                symbol="circle",
                size=7,
                spPr=GraphicalProperties(solidFill=color, ln=LineProperties(solidFill=color)),
            )
            series.graphicalProperties.line.noFill = True
        else:
            series = Series(idx=index, order=index)
            series.cat = axis
            series.val = NumDataSource(numRef=numbers(data))
            if spec.chart == "line":
                series.smooth = False
        series.tx = SeriesLabel(v=item.name)
        chart.series.append(series)
    if spec.title:
        chart.title = spec.title
    if spec.chart == "pie":
        # Each slice's share, as the other document writers label a pie.
        chart.dataLabels = DataLabelList(
            showPercent=True,
            showVal=False,
            showLegendKey=False,
            showCatName=False,
            showSerName=False,
        )
    else:
        chart.x_axis.delete = False
        chart.y_axis.delete = False
        if spec.chart == "bar":
            # Categories read from the top, in the order of their cells.
            chart.x_axis.scaling.orientation = "maxMin"
            chart.x_axis.axPos, chart.y_axis.axPos = "l", "b"
        else:
            chart.x_axis.axPos, chart.y_axis.axPos = "b", "l"
        if spec.x_title:
            chart.x_axis.title = spec.x_title
        if spec.y_title:
            chart.y_axis.title = spec.y_title
        if spec.number_format:
            chart.y_axis.numFmt = NumFmt(formatCode=spec.number_format, sourceLinked=False)
    if not spec.legend:
        chart.legend = None
    chart.width, chart.height = _CHART_CM
    book[plan.sheet].add_chart(chart, plan.anchor)


def _check_charts(data: bytes, plans: list[_ChartPlan]) -> None:
    from .office.charts import xlsx_charts

    expected: dict[str, list[_ChartPlan]] = {}
    for plan in plans:
        expected.setdefault(plan.sheet, []).append(plan)
    found = xlsx_charts(data)
    if set(found) != set(expected):
        raise OutputError("The workbook's charts didn't match.")
    for sheet, wanted in expected.items():
        saved = found[sheet]
        if len(saved) != len(wanted):
            raise OutputError("The workbook's charts didn't match.")
        for entry, plan in zip(saved, wanted, strict=True):
            series = entry["series"]
            if (
                entry["chart"] != plan.spec.chart
                or entry["title"] != (plan.spec.title or None)
                or entry.get("anchor") != plan.anchor
                or [item["name"] for item in series] != [item.name for item in plan.spec.series]
                or [item.get("values_range") for item in series]
                != [data.reference for data in plan.values]
                or any(
                    item["points"] != len(plan.categories.cells)
                    or item.get("categories_range") != plan.categories.reference
                    for item in series
                )
                or entry.get("x_title") != (plan.spec.x_title or None)
                or entry.get("y_title") != (plan.spec.y_title or None)
                or entry.get("number_format")
                != (plan.spec.number_format if plan.spec.chart != "pie" else None)
            ):
                raise OutputError("A saved chart didn't match what was asked for.")


def _calculate(prepared: list) -> bool:
    """Give each formula its result, and refuse one that needs a sheet the workbook doesn't have."""
    from .office import sheets
    from .office.formula_results import FormulaResults, misplaced_reference

    formulas = [
        (name, row, column, values)
        for name, _, columns, _ in prepared
        for column, (_, values) in enumerate(columns, 1)
        for row, value in enumerate(values, 2)
        if isinstance(value, _Formula)
    ]
    if not formulas:
        return False
    names = [name for name, *_ in prepared]
    last_cells = {name.casefold(): (count, len(headers)) for name, headers, _, count in prepared}
    for name, row, column, values in formulas:
        text = values[row - 2].text
        try:
            text = sheets._formula_sheets(text, names)
        except ValueError as exc:
            raise OutputError(str(exc)) from None
        values[row - 2] = _Formula(text)
        if wrong := misplaced_reference(text, (name, row, column), last_cells):
            raise OutputError(
                f"{text[:80]} in row {row} of {name!r} points at the wrong cell: {wrong}. "
                "The headers are row 1 and the first line after them is row 2."
            )
    tables = {name.casefold(): (headers, columns) for name, headers, columns, _ in prepared}

    def read(sheet: str, row: int, column: int) -> object:
        headers, columns = tables[sheet]
        if column > len(headers):
            return None
        if row == 1:
            return headers[column - 1]
        values = columns[column - 1][1] if columns else ()
        value = values[row - 2] if row - 2 < len(values) else None
        return (value.text,) if isinstance(value, _Formula) else value

    results = FormulaResults(read)
    found = [results.of(name, row, column) for name, row, column, _ in formulas]
    for (name, row, column, values), result in zip(formulas, found, strict=True):
        if result is None and results.divides_by_zero(name, row, column):
            text = values[row - 2].text
            inside = text[1:] if len(text) <= 80 else "the formula"
            raise OutputError(
                f"{text[:80]} in row {row} of {name!r} would show #DIV/0!, because it divides by "
                "zero or by an empty cell. If the cells are the right ones, give it what to show "
                f'instead: =IFERROR({inside}, ""), and the same for the others in its column.'
            )
        values[row - 2] = _Formula(values[row - 2].text, result)
    return True


def _shown_values(prepared: list) -> list:
    """The sheets with each formula as its result, for a chart that plots it."""
    return [
        (
            name,
            headers,
            [
                (formats, [v.result if isinstance(v, _Formula) else v for v in values])
                for formats, values in columns
            ],
            count,
        )
        for name, headers, columns, count in prepared
    ]


def _save_results(path: Path, prepared: list) -> None:
    """Save each formula's result beside it, as Excel does, for whatever shows the file without
    calculating it."""
    from lxml import etree
    from openpyxl.utils import get_column_letter

    from .office import calculation

    original = path.read_bytes()
    with zipfile.ZipFile(io.BytesIO(original)) as archive:
        parts = calculation._worksheets(archive)
    changed = {}
    for name, _, columns, _ in prepared:
        results = {
            f"{get_column_letter(column)}{row}": value.result
            for column, (_, values) in enumerate(columns, 1)
            for row, value in enumerate(values, 2)
            if isinstance(value, _Formula) and value.result is not None
        }
        if not results:
            continue
        part, tree = parts[name]
        for cell in tree.iter(f"{{{calculation.NS}}}c"):
            if cell.get("r") not in results:
                continue
            calculation.save_result(cell, results[cell.get("r")])
        changed[part] = etree.tostring(tree, xml_declaration=True, encoding="UTF-8")
    if changed:
        calculation._write_parts(original, changed, path)


def _print_on_one_width(sheet, anchors: list[str]) -> None:
    """Print the header on every page and the columns side by side, with the charts that start at
    ``anchors``, unless they would shrink to under half their size."""
    from openpyxl.utils.cell import column_index_from_string, coordinate_from_string

    from .office.sheets import EXCEL_DIGIT, PAPERS, PRINTABLE

    sheet.page_setup.paperSize = PAPERS["A4"]
    sheet.print_title_rows = "1:1"
    columns = [column.width * EXCEL_DIGIT + 5 for column in sheet.column_dimensions.values()]
    width = sum(columns)
    for anchor in anchors:
        before = column_index_from_string(coordinate_from_string(anchor)[0]) - 1
        empty = max(0, before - len(columns)) * _EMPTY_COLUMN
        width = max(width, sum(columns[:before]) + empty + _CHART_CM[0] / 2.54 * 96)
    if PRINTABLE["portrait"][0] < width <= 2 * PRINTABLE["landscape"][0]:
        # A little smaller, a list stays upright, with more rows to a page.
        upright = width * 0.75 <= PRINTABLE["portrait"][0]
        sheet.page_setup.orientation = "portrait" if upright else "landscape"
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0


def _workbook(
    spec: dict, checkpoint: Callable[[], None]
) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment
    from openpyxl.styles.fonts import DEFAULT_FONT
    from openpyxl.utils import get_column_letter

    sheets = spec.get("sheets")
    if not isinstance(sheets, list) or not 1 <= len(sheets) <= MAX_SHEETS:
        raise OutputError(f"Provide between 1 and {MAX_SHEETS} sheets.")
    prepared = []
    pending = []
    names = set()
    for sheet in sheets:
        checkpoint()
        if not isinstance(sheet, dict):
            raise OutputError("Provide a name and rows for each sheet.")
        _only_fields(
            sheet,
            _SHEET_FIELDS,
            "A sheet",
            "Each sheet takes name, rows, formats and charts.",
            ("column_formulas",),
            "only with rows_from. Beside typed rows, write each formula as a cell of its row.",
        )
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
        formats = _cell_formats(sheet.get("formats") or {}, rows)
        converted = []
        for header, column_formats, column in (
            zip(rows[0], formats, zip(*rows[1:], strict=True), strict=True) if len(rows) > 1 else []
        ):
            values = list(column)
            for index, (fmt, value) in enumerate(zip(column_formats, values, strict=True)):
                if (
                    fmt == "General"
                    or value is None
                    or isinstance(value, _Formula)
                    or _is_label(value)
                ):
                    continue
                if _date_parts(fmt):
                    try:
                        values[index] = _written_date(value, fmt)
                    except (ValueError, TypeError) as exc:
                        raise OutputError(
                            f"Column {header!r} has the format {fmt}, and {value!r} is not such "
                            "a date. Write its dates like 2026-12-31."
                        ) from exc
                elif type(value) not in (int, float):
                    raise OutputError(
                        f"Column {header!r} has the format {fmt}, and {value!r} is not a "
                        "number. Write numbers as numbers, without a sign or unit."
                    )
            converted.append((column_formats, values))
        prepared.append((name, rows[0], converted, len(rows)))
        pending.extend(_sheet_charts(sheet.get("charts"), name, len(pending)))
    calculated = _calculate(prepared)
    plans = _plan_charts(pending, _shown_values(prepared) if calculated else prepared)

    def write(path: Path) -> None:
        book = Workbook()
        book.remove(book.active)
        book.security = None  # An empty protection would keep Work from changing the layout.
        heading = copy(DEFAULT_FONT)
        heading.bold = True
        # Beside a text of several lines, a row's other cells start where the text does.
        on_top = Alignment(vertical="top")
        in_lines = Alignment(vertical="top", wrap_text=True)
        try:
            for name, headers, columns, count in prepared:
                sheet = book.create_sheet(name)
                sheet.freeze_panes = "A2"
                wrapped = set()
                for col, header in enumerate(headers, 1):
                    cell = sheet.cell(1, col, header)
                    cell.data_type = "s"
                    cell.font = heading
                    width = len(header)
                    if count > 1:
                        _, values = columns[col - 1]
                        shown = [v.result if isinstance(v, _Formula) else v for v in values]
                        if {type(value) for value in shown if value not in (None, "")} in (
                            {int},
                            {float},
                            {int, float},
                        ):
                            cell.alignment = Alignment(horizontal="right")
                        for index, (fmt, value) in enumerate(
                            zip(*columns[col - 1], strict=True), 2
                        ):
                            if index % 512 == 0:
                                checkpoint()
                            cell = sheet.cell(index, col)
                            if isinstance(value, _Formula):
                                cell.value = value.text
                                cell.number_format = fmt
                                width = max(width, len(_display_cell(value.shown(), fmt)))
                                continue
                            cell.value = "" if value is None else value
                            if value is None or isinstance(value, str):
                                cell.data_type = "s"
                            cell.number_format = fmt
                            lines = _display_cell(value, fmt).splitlines() or [""]
                            length = max(map(len, lines))
                            if isinstance(value, str) and (
                                length > _WIDEST_COLUMN or len(lines) > 1
                            ):
                                cell.alignment = in_lines
                                wrapped.add(index)
                            width = max(width, length)
                    sheet.column_dimensions[get_column_letter(col)].width = min(
                        _WIDEST_COLUMN, max(10, width + 2)
                    )
                for row in wrapped:
                    for cell in sheet[row]:
                        cell.alignment = in_lines if cell.alignment.wrap_text else on_top
                _print_on_one_width(sheet, [p.anchor for p in plans if p.sheet == name])
            for plan in plans:
                checkpoint()
                _add_chart(book, plan)
            if calculated:
                # The saved results are for previews: the person's program works them out itself.
                book.calculation.fullCalcOnLoad = True
            book.save(path)
        finally:
            book.close()
        if calculated:
            _save_results(path, prepared)

    def verify(path: Path) -> dict:
        # A formula stands only where one was asked for.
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
                for column, saved in enumerate(columns, 1):
                    for row, (fmt, expected) in enumerate(zip(*saved, strict=True), 2):
                        if row % 512 == 0:
                            checkpoint()
                        cell = sheet.cell(row, column)
                        actual = cell.value
                        if isinstance(expected, _Formula):
                            if (
                                cell.data_type != "f"
                                or actual != expected.text
                                or cell.number_format != fmt
                            ):
                                raise OutputError("A saved formula didn't match.")
                            continue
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
                    [
                        _display_cell(
                            columns[cell.column - 1][1][cell.row - 2].shown()
                            if cell.data_type == "f"
                            else cell.value,
                            cell.number_format,
                        )
                        for cell in row
                    ]
                    for row in sheet.iter_rows(
                        min_row=1,
                        max_row=min(count, MAX_ROWS + 1),
                        max_col=min(len(headers), MAX_COLS),
                    )
                ]
                previews.append(_sheet_preview(name, preview_rows, count - 1))
        finally:
            book.close()
        _check_charts(path.read_bytes(), plans)
        return _table_preview(previews)

    return write, verify


def _read_csv(source: TextIO) -> dict:
    """The rows of a CSV saved here, with decimalComma when it was saved with that."""

    def rows(delimiter: str) -> list[list[str]]:
        source.seek(0)
        return list(islice(csv.reader(source, delimiter=delimiter), 100_001))

    # Every row saved here is as wide as the headings, so a wrong separator shows.
    def width(table: list[list[str]]) -> int:
        widths = {len(row) for row in table}
        return widths.pop() if len(widths) == 1 else 0

    plain = rows(",")
    if width(plain) < 2:
        split = rows(";")
        if width(split) > 1:
            return {"rows": split, "decimalComma": True}
    return {"rows": plain}


def _csv_file(
    spec: dict, stem: str, checkpoint: Callable[[], None]
) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    cells = _rows(spec.get("rows"), spreadsheet=False, checkpoint=checkpoint)
    comma = spec.get("decimalComma", False)
    if type(comma) is not bool:
        raise OutputError("decimalComma is true or false.")
    # A spreadsheet program set to write 1,5 splits a CSV at semicolons, and takes 1.5 for text
    # or a date.
    delimiter = ";" if comma else ","

    def shown(cell: object) -> str:
        if cell is None:
            return ""
        return str(cell).replace(".", ",") if comma and type(cell) is float else str(cell)

    rows = [[shown(cell) for cell in row] for row in cells]

    def write(path: Path) -> None:
        with path.open("w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file, delimiter=delimiter)
            for start in range(0, len(rows), 512):
                checkpoint()
                writer.writerows(rows[start : start + 512])

    def verify(path: Path) -> dict:
        with path.open(newline="", encoding="utf-8-sig") as file:
            if list(csv.reader(file, delimiter=delimiter, strict=True)) != rows:
                raise OutputError("The saved CSV rows didn't match.")
        preview = [
            [cell[:MAX_PREVIEW_CELL] for cell in row[:MAX_COLS]] for row in rows[: MAX_ROWS + 1]
        ]
        return _table_preview([_sheet_preview(stem, preview, len(rows) - 1)])

    return write, verify


def _plain_preview(lines: Iterable[str]) -> dict:
    return {"text": "\n".join(line[:300] for line in islice(lines, 20))}


def _text_content(spec: dict, *, program: bool = False) -> str:
    text = spec.get("text")
    if not isinstance(text, str) or not text.strip():
        raise OutputError("Provide the document text.")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise OutputError("The file is larger than 25 MB.")
    return safe_content(text, program=program)


_SVG_ROOT = "{http://www.w3.org/2000/svg}svg"
_BLOCK_FILES = {".ics": "VCALENDAR", ".vcf": "VCARD"}


def _text_file(spec: dict, suffix: str) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    text = _text_content(spec, program=output_format(suffix)[0] == "code")
    if suffix == ".json":

        def reject_nonfinite(_: str) -> None:
            raise OutputError("Use finite numbers in JSON.")

        try:
            json.loads(text, parse_constant=reject_nonfinite)
        except json.JSONDecodeError as exc:
            raise OutputError("Provide valid JSON without surrounding formatting.") from exc
    if suffix in (".svg", ".xml"):
        from lxml import etree

        try:
            root = etree.fromstring(
                text.strip().encode("utf-8"),
                etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False),
            )
        except etree.XMLSyntaxError as exc:
            raise OutputError(f"Programs couldn't open this file: {exc}") from None
        if suffix == ".svg" and root.tag != _SVG_ROOT:
            raise OutputError(
                'A drawing starts with <svg xmlns="http://www.w3.org/2000/svg">. Without that '
                "address programs show nothing."
            )
    if outermost := _BLOCK_FILES.get(suffix):
        try:
            text = ready_to_open(text, outermost)
        except ValueError as exc:
            raise OutputError(f"{exc} Other programs couldn't open the file as it is.") from None

    def write(path: Path) -> None:
        path.write_bytes(text.encode("utf-8"))

    def verify(path: Path) -> dict:
        if path.read_bytes().decode("utf-8") != text:
            raise OutputError("The saved text didn't match.")
        return _plain_preview(unfolded(text) if outermost else text.splitlines())

    return write, verify


def _poster(image) -> str:
    """A small copy of the picture for its card, as large as a card may carry."""
    from PIL import Image

    if image.has_transparency_data:
        # A JPEG has no see-through parts: on paper, not on the black that lies behind them.
        clear = image.convert("RGBA")
        image = Image.new("RGBA", clear.size, "white")
        image.alpha_composite(clear)
    with image.convert("RGB") as preview:
        side = 340
        while True:
            preview.thumbnail((side, side))
            buffer = io.BytesIO()
            preview.save(buffer, format="JPEG", quality=63)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            if len(encoded) < 38_000:
                return "data:image/jpeg;base64," + encoded
            # Much detail takes more room.
            side = side * 9 // 10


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


class _WordRun(NamedTuple):
    """Words of a paragraph that look the same, and the address they open, if any."""

    text: str
    bold: bool = False
    italic: bool = False
    url: str = ""


@dataclass(frozen=True)
class _WordLine:
    """One paragraph: its runs and its style, or a rule across the page."""

    runs: list[_WordRun]
    style: str = "Normal"
    rule: bool = False

    @property
    def text(self) -> str:
        return "".join(run.text for run in self.runs)


def _inside_a_word(text: str, start: int, end: int) -> bool:
    """Whether text[start:end] touches a letter or digit, as the sign in 5*3*2 does.

    Scripts written without spaces have no such boundary, so their characters don't count.
    """
    around = text[start - 1 : start] if start else ""
    around += text[end : end + 1]
    return any(c.isalnum() and unicodedata.east_asian_width(c) not in "WF" for c in around)


def _keep_link_source(parser) -> None:
    """Have each link's tokens keep, in ``meta["source"]``, the signs written before and after it."""
    from markdown_it.rules_inline import autolink, link

    def keeping(rule):
        def wrapped(state, silent: bool) -> bool:
            start, known = state.pos, len(state.tokens)
            if not rule(state, silent):
                return False
            if not silent:
                begin = next(t for t in state.tokens[known:] if t.type == "link_open")
                begin.meta["source"] = state.src[start]
                end = state.pos - 1
                if rule is link:
                    end = state.md.helpers.parseLinkLabel(state, start, True)
                state.tokens[-1].meta["source"] = state.src[end : state.pos]
            return True

        return wrapped

    parser.inline.ruler.at("link", keeping(link))
    parser.inline.ruler.at("autolink", keeping(autolink))


def _word_line(parser, text: str, *, header: bool = False, style: str = "Normal") -> _WordLine:
    from .office.source_links import source_url

    # A line that is only a break is an empty line.
    plain = (
        "" if LINE_BREAK.fullmatch(text) else text if "`" in text else LINE_BREAK.sub("\n", text)
    )
    literal = _WordLine([_WordRun(plain, header)] if plain else [], style)
    if not plain:
        return literal
    if not any(sign in text for sign in ("*", "_", "](", "<", "://", "www.")):
        return literal
    # Only interpret links and strong and emphasized spans when the parser can account for the
    # entire source verbatim. Keep escapes, code and other unsupported markup literal.
    pieces: list[tuple[str, str]] = []
    opened: list[tuple[int, int]] = []
    urls: dict[int, str] = {}
    position = 0
    for token in parser.parseInline(text)[0].children:
        value = token.markup
        if token.type == "text":
            value = token.content
        elif token.type == "code_inline":
            value = token.markup + token.content + token.markup
        elif token.type == "hardbreak" and LINE_BREAK.fullmatch(token.markup):
            value = token.markup
        elif token.type in ("link_open", "link_close"):
            value = token.meta.get("source", "")
            if token.type == "link_open":
                url = source_url(token.attrGet("href"))
                if url is None:  # Nothing a reader could open.
                    return literal
                urls[len(pieces)] = url
            elif pieces[-1][0] == "link_open":  # No words to click: it would vanish.
                return literal
        elif token.type not in ("strong_open", "strong_close", "em_open", "em_close"):
            return literal
        end = position + len(value)
        pieces.append((token.type, value))
        if token.type == "em_open":
            opened.append((len(pieces) - 1, position))
        elif token.type == "em_close":
            first, start = opened.pop()
            if _inside_a_word(text, start, end):
                pieces[first] = pieces[-1] = ("text", value)
        position = end
    if "".join(value for _, value in pieces) != text:
        return literal
    runs = []
    strong = emphasis = 0
    url = ""
    for index, (kind, value) in enumerate(pieces):
        if kind in ("link_open", "link_close"):
            url = urls.get(index, "")
        elif kind in ("strong_open", "strong_close"):
            strong += 1 if kind == "strong_open" else -1
        elif kind in ("em_open", "em_close"):
            emphasis += 1 if kind == "em_open" else -1
        elif value:
            value = "\n" if kind == "hardbreak" else value
            runs.append(_WordRun(value, header or strong > 0, emphasis > 0, url))
    line = _WordLine(runs, style)
    safe_content(line.text)
    return line


_HTML_TAG = re.compile(r"<(/?)([a-z][a-z0-9]*)(?:\s[^<>]*)?/?>", re.IGNORECASE)
_HTML_LAYOUT = frozenset(
    "a b big blockquote center div em font h1 h2 h3 h4 h5 h6 i li mark ol p pre s small span "
    "strong sub sup table td th tr u ul".split()
)
_HTML_ALONE = frozenset(("hr", "img"))


def _refuse_html(text: str) -> None:
    """HTML in a Word or PDF text would be printed as it is written, so say what to use.

    A placeholder such as <name> is not HTML, and a tag inside code is there to be read.
    """
    from markdown_it import MarkdownIt

    tags = []
    for token in MarkdownIt("commonmark", {"html": True}).enable("table").parse(text):
        for item in (token, *(token.children or ())):
            if item.type in ("html_block", "html_inline"):
                tags += _HTML_TAG.findall(item.content)
    names = [(closing, name.lower()) for closing, name in tags]
    closed = {name for closing, name in names if closing}
    found = [
        name
        for closing, name in names
        if not closing and (name in _HTML_ALONE or (name in _HTML_LAYOUT and name in closed))
    ]
    if found:
        listed = ", ".join(f"<{name}>" for name in list(dict.fromkeys(found))[:5])
        raise OutputError(
            f"The text has HTML tags ({listed}), which this file would show as they are written. "
            "Use Markdown: # to ###### for headings (# is the largest), **bold**, *italic*, - for "
            "a list. Font size, color and alignment go "
            "in style. To show a tag to the reader, put it in backticks."
        )


_BULLET = re.compile(r"[ \t]*[-+*][ \t]+(\S.*)")
_NUMBER = re.compile(r"(?:\s*\d{1,9}[.)][ \t]+)?")


def _word_parser():
    from markdown_it import MarkdownIt

    parser = MarkdownIt("commonmark", {"html": False}).enable("table")
    with_line_breaks(with_bare_links(with_cjk_emphasis(parser)))
    _keep_link_source(parser)
    return parser


def _word_blocks(text: str) -> list[_WordLine | list[list[_WordLine]]]:
    """Style top-level headings, bullets, rules, strong and emphasized spans and pipe tables."""
    from markdown_it.rules_block.table import escapedSplit

    from .documents.__main__ import TASK_BOX, task_sign
    from .office.word import MAX_PARAGRAPHS, table_width

    lines = text.splitlines()
    parser = _word_parser()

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
    bullets: dict[int, str] = {}
    depth = 0
    for token in tokens:
        if token.type in ("bullet_list_open", "ordered_list_open"):
            depth += 1
        elif token.type in ("bullet_list_close", "ordered_list_close"):
            depth -= 1
        elif token.type == "list_item_open" and token.markup in ("-", "+", "*"):
            # Word's own bullet styles go three levels deep.
            style = "List Bullet" if depth == 1 else f"List Bullet {min(depth, 3)}"
            bullets.setdefault(token.map[0], style)

    def written(start: int, end: int):
        for number in range(start, end):
            item = _BULLET.fullmatch(lines[number]) if number in bullets else None
            if item:
                line = (
                    TASK_BOX.sub(task_sign, item[1], count=1)
                    if TASK_BOX.match(item[1])
                    else item[1]
                )
                yield _word_line(parser, line, style=bullets[number])
            else:
                yield _word_line(parser, lines[number])

    for index, token in enumerate(tokens):
        if not token.map:
            continue
        heading = token.type == "heading_open" and token.markup.startswith("#")
        code = token.type in ("code_block", "fence")
        table_start = token.type == "table_open"
        rule = token.type == "hr"
        if not code and (token.level or not (heading or table_start or rule)):
            continue
        start, end = token.map
        blocks.extend(written(cursor, start))
        cursor = end
        if rule:
            blocks.append(_WordLine([], rule=True))
            continue
        if code:
            blocks.extend(_WordLine([_WordRun(line)] if line else []) for line in lines[start:end])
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
    blocks.extend(written(cursor, len(lines)))
    return blocks


# What a document's style can set, for which of its headings: title is every # heading.
_STYLE_LEVELS = {"title": (1,), "headings": (2, 3, 4, 5, 6), "body": ()}
_STYLE_SETTINGS = ("size", "color", "align")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def _in_the_style(spec: dict) -> dict:
    """The request with the looks of its parts, given beside the style, put into it."""
    style = spec.get("style") or {}
    beside = {
        part: spec[part]
        for part in _STYLE_LEVELS
        if isinstance(spec.get(part), dict) and spec[part]
    }
    if not beside or not isinstance(style, dict) or any(style.get(part) for part in beside):
        return spec
    kept = {key: value for key, value in spec.items() if key not in beside}
    return {**kept, "style": {**style, **beside}}


def _document_style(style: object) -> dict[str, dict]:
    """The checked font size (points), color (#RRGGBB) and alignment of a document's parts."""
    if not _given(style):
        return {}
    if not isinstance(style, dict):
        raise OutputError("style takes title, headings and body, each with size, color and align.")
    _only_fields(style, _STYLE_LEVELS, "style", "It takes title, headings and body.")
    checked = {}
    for part, look in style.items():
        if not _given(look):
            continue
        where = f"style.{part}"
        if not isinstance(look, dict):
            raise OutputError(f"{where} takes size, color and align.")
        _only_fields(look, _STYLE_SETTINGS, where, "It takes size, color and align.")
        look = {key: value for key, value in look.items() if _given(value)}
        size = look.get("size", 11)
        if isinstance(size, bool) or not isinstance(size, int | float) or not 6 <= size <= 72:
            raise OutputError(f"{where}: size is a number of points from 6 to 72.")
        color = look.get("color", "#000000")
        if not isinstance(color, str) or not _COLOR.fullmatch(color):
            raise OutputError(f"{where}: color is written as #RRGGBB, such as #C00000.")
        if look.get("align", "center") not in ("center", "justify"):
            raise OutputError(f"{where}: align is center or justify. Leave it out for the usual.")
        if look:
            checked[part] = look
    return checked


def _word_styles(doc, part: str) -> list:
    return [doc.styles[f"Heading {n}"] for n in _STYLE_LEVELS[part]] or [doc.styles["Normal"]]


def _set_word_style(doc, style: dict[str, dict]) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    if "align" in style.get("body", {}):
        # Word's headings follow the text's alignment unless they have their own.
        for part in ("title", "headings"):
            for target in _word_styles(doc, part):
                target.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT
    for part, look in style.items():
        for target in _word_styles(doc, part):
            if "size" in look:
                target.font.size = Pt(look["size"])
                # Right-to-left text takes its size from a setting of its own.
                properties = target.element.get_or_add_rPr()
                for old in properties.findall(qn("w:szCs")):
                    properties.remove(old)
                complex_size = OxmlElement("w:szCs")
                complex_size.set(qn("w:val"), str(round(look["size"] * 2)))
                properties.find(qn("w:sz")).addnext(complex_size)
            if "color" in look:
                target.font.color.rgb = RGBColor.from_string(look["color"][1:].upper())
            if "align" in look:
                target.paragraph_format.alignment = WD_ALIGN_PARAGRAPH[look["align"].upper()]


def _word_runs(paragraph) -> list[_WordRun]:
    """The words of a saved paragraph, with those that are links."""
    runs = []
    for item in paragraph.iter_inner_content():
        url = getattr(item, "url", "")
        for run in getattr(item, "runs", (item,)):
            if run.text:
                runs.append(_WordRun(run.text, bool(run.bold), bool(run.italic), url))
    return runs


def _read_word_style(doc) -> dict[str, dict]:
    """The style make_owl_file set, as it takes it: what differs from a new document."""
    from docx import Document

    def looks(target) -> dict:
        size, color = target.font.size, target.font.color.rgb
        align = target.paragraph_format.alignment
        return {
            "size": float(size.pt) if size else None,
            "color": f"#{color}" if color else None,
            "align": align.name.lower() if align is not None else None,
        }

    plain = Document()
    found = {}
    for part in _STYLE_LEVELS:
        try:
            now, usual = looks(_word_styles(doc, part)[0]), looks(_word_styles(plain, part)[0])
        except KeyError:  # Another program's document can lack a style.
            continue
        look = {key: value for key, value in now.items() if value and value != usual[key]}
        if look.get("align") not in (None, "center", "justify"):
            del look["align"]
        if look:
            found[part] = look
    return found


def _document(spec: dict, suffix: str) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    text = _text_content(spec)
    _refuse_html(text)
    style = _document_style(spec.get("style"))
    if suffix == ".docx":
        from docx import Document
        from docx.shared import Pt
        from docx.table import Table

        from .office.word import (
            add_rule,
            add_table,
            has_heading_row,
            hide_bullet,
            is_rule,
            link_run,
            set_text_direction,
            use_a4,
        )

        blocks = _word_blocks(text)

        def fill(paragraph, line: _WordLine) -> None:
            for words in line.runs:
                run = paragraph.add_run(words.text)
                if words.bold:
                    run.bold = True
                if words.italic:
                    run.italic = True
                if words.url:
                    link_run(paragraph, run, words.url)

        def write(path: Path) -> None:
            doc = Document()
            use_a4(doc)
            # Each written line is a paragraph, and the blank ones between them are the space: with
            # the template's own on top, a letter is spread over twice the pages.
            doc.styles["Normal"].paragraph_format.space_after = Pt(0)
            _set_word_style(doc, style)
            for block in blocks:
                if isinstance(block, _WordLine) and block.rule:
                    add_rule(doc)
                elif isinstance(block, _WordLine):
                    paragraph = doc.add_paragraph(
                        style=None if block.style == "Normal" else block.style
                    )
                    fill(paragraph, block)
                    if block.style.startswith("List Bullet") and block.text.startswith(("☐", "☑")):
                        hide_bullet(paragraph)
                else:
                    # Markdown has no table without headings; empty ones mean that.
                    heading = len(block) == 1 or any(cell.text for cell in block[0])
                    rows = block if heading else block[1:]
                    table = add_table(doc, [[cell.text for cell in row] for row in rows], heading)
                    for row, values in zip(table.rows, rows, strict=True):
                        for cell, value in zip(row.cells, values, strict=True):
                            fill(cell.paragraphs[0], value)
            set_text_direction(doc)
            doc.save(path)

        def read(paragraph) -> _WordLine:
            return _WordLine(_word_runs(paragraph), paragraph.style.name, is_rule(paragraph))

        def verify(path: Path) -> dict:
            reopened = []
            for block in Document(path).iter_inner_content():
                if isinstance(block, Table):
                    rows = [
                        [read(c.paragraphs[0]) for c in row.cells if len(c.paragraphs) == 1]
                        for row in block.rows
                    ]
                    if not has_heading_row(block):
                        rows.insert(0, [_WordLine([]) for _ in rows[0]])
                    reopened.append(rows)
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

    from .documents.__main__ import (
        PdfContentError,
        ShapingError,
        UnsupportedGlyphsError,
        _make_pdf,
    )

    def write(path: Path) -> None:
        try:
            _make_pdf(text, path, path.stem, style=style)
        except UnsupportedGlyphsError as exc:
            raise OutputError(
                f"The PDF fonts can't draw these characters: {' '.join(exc.characters)} "
                "Write the PDF without them, or make a Word file, which keeps them."
            ) from exc
        except ShapingError as exc:
            raise OutputError(
                "A PDF can't show this text's script (Arabic, Hebrew, Hindi, Thai and similar) "
                "correctly. Make a Word file, which does."
            ) from exc
        except PdfContentError as exc:
            raise OutputError(f"{exc} Or make a Word file instead.") from exc

    def verify(path: Path) -> dict:
        import pypdfium2

        from .documents import PDFIUM_LOCK

        with PDFIUM_LOCK, closing(pypdfium2.PdfDocument(path)) as pdf:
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


READ_ROWS = 2_000
READ_BYTES = 120_000
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _folded(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def _owl_folder(root: Path, owl_id: object) -> Path:
    """This owl's own folder under the output root."""
    if (
        not isinstance(owl_id, str)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,199}", owl_id)
        or owl_id.endswith(".")
        or PureWindowsPath(owl_id).is_reserved()
    ):
        raise OutputError("I couldn't find this owl's output folder.")
    folder = root / owl_id
    if folder.resolve() != root.resolve() / owl_id:
        raise OutputError("I couldn't use this owl's output folder.")
    return folder


def owl_outputs(root: Path, owl_id: str, *, limit: int = 2_000) -> list[tuple[str, Path]]:
    """This owl's saved files, newest first, as (path under the output root, file)."""
    folder = _owl_folder(root, owl_id)
    try:
        days = sorted(
            (day for day in folder.iterdir() if _DAY.fullmatch(day.name) and not day.is_symlink()),
            key=lambda day: day.name,
            reverse=True,
        )
    except (FileNotFoundError, NotADirectoryError):
        return []
    found: list[tuple[str, Path]] = []
    for day in days:
        entries = []
        try:
            for item in day.iterdir():
                if item.name.startswith("."):
                    continue
                info = item.lstat()
                if stat.S_ISREG(info.st_mode):
                    entries.append((info.st_mtime_ns, item.name, item))
        except (NotADirectoryError, FileNotFoundError):
            continue
        for _, name, item in sorted(entries, reverse=True):
            found.append((f"{owl_id}/{day.name}/{name}", item))
            if len(found) >= limit:
                return found
    return found


def _earlier_output(root: Path, owl_id: str, *, name: object, path: object) -> tuple[str, Path]:
    """One saved file of this owl: the copy at path, or the newest one with this name."""
    outputs = owl_outputs(root, owl_id)
    if _given(path):
        match = next((item for item in outputs if item[0] == path), None)
        if match is None:
            raise OutputError("That path isn't one of this owl's saved files.")
        return match
    if not isinstance(name, str) or not name.strip():
        raise OutputError("Give the name of the saved file.")
    wanted = _folded(name.strip())
    match = next((item for item in outputs if _folded(item[1].name) == wanted), None)
    if match is None:
        recent = list(dict.fromkeys(item[1].name for item in outputs))[:15]
        listing = ", ".join(recent) if recent else "none yet"
        raise OutputError(
            f"This owl has no saved file named {name}. Its recent files: {listing}. A file it "
            "made another way, or got from the person, is in its working folder: open it there."
        )
    return match


def _cell_value(value: object, number_format: str) -> object:
    if isinstance(value, datetime):
        if _date_parts(number_format) or value == datetime.combine(
            value.date(), datetime.min.time()
        ):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, (date, dt_time)):
        return value.isoformat()
    if value == "":
        return None
    if type(value) in (str, int, float, bool) or value is None:
        return value
    return str(value)


def _written_formula(value: object) -> str:
    """A formula of a saved workbook that make_owl_file can write again, or nothing."""
    from .office import sheets

    if not isinstance(value, str):
        return ""
    try:
        return sheets._formula(value)
    except ValueError:
        return ""


def _read_workbook(data: bytes) -> tuple[dict, list[str]]:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    from .office.charts import xlsx_charts

    notes = []
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    values = None
    sheets = []
    try:
        for sheet in book.worksheets:
            rows, formats_seen = [], []
            for row in sheet.iter_rows(max_col=256, max_row=100_001):
                rows.append(row)
            width = max(
                (
                    index
                    for row in rows
                    for index, cell in enumerate(row, 1)
                    if cell.value not in (None, "")
                ),
                default=0,
            )
            while rows and all(cell.value in (None, "") for cell in rows[-1][:width]):
                rows.pop()
            formulas = any(getattr(cell, "data_type", "") == "f" for row in rows for cell in row)
            unread = False
            if formulas and values is None:
                values = load_workbook(
                    io.BytesIO(data), read_only=True, data_only=True, keep_links=False
                )
            cached = (
                [list(row) for row in values[sheet.title].iter_rows(max_col=256, max_row=len(rows))]
                if formulas
                else None
            )
            table = []
            results = {}
            for index, row in enumerate(rows):
                cells = list(row[:width]) + [None] * (width - len(row[:width]))
                line = []
                for column, cell in enumerate(cells):
                    fmt = getattr(cell, "number_format", "General") or "General"
                    value = getattr(cell, "value", None)
                    if cached is not None and getattr(cell, "data_type", "") == "f":
                        value = cached[index][column].value if column < len(cached[index]) else None
                        if index and (written := _written_formula(cell.value)):
                            # A formula that came to empty text was calculated all the same.
                            empty = value is None and cached[index][column].data_type == "str"
                            results[f"{get_column_letter(column + 1)}{index + 1}"] = (
                                "" if empty else _cell_value(value, fmt)
                            )
                            formats_seen.append((column, index + 1, fmt, written))
                            line.append({"formula": written})
                            continue
                        unread = True
                    elif index and isinstance(value, str) and value.startswith("="):
                        value = f"'{value}"
                    if index:
                        formats_seen.append((column, index + 1, fmt, value))
                    line.append(_cell_value(value, fmt))
                table.append(line)
            formats = _formats_read(table[0] if table else [], formats_seen)
            entry = {"name": sheet.title, "rows": table}
            if results:
                # What the formulas came to when the file was last calculated; not saved back.
                entry["results"] = results
            if unread:
                notes.append(
                    f"Some formulas of sheet {sheet.title!r} can't be kept by make_owl_file: they "
                    "are read as their last calculated values and would be saved as values."
                )
            if formats:
                entry["formats"] = formats
            sheets.append(entry)
    finally:
        book.close()
        if values is not None:
            values.close()

    saved = xlsx_charts(data)
    for entry in sheets:
        charts = []
        for chart in saved.get(entry["name"], []):
            series = chart["series"]
            ranges = {item.get("categories_range") for item in series}
            if (
                chart["chart"] not in {"column", "bar", "line", "pie", "scatter"}
                or not series
                or len(ranges) != 1
                or None in ranges
                or any(not item.get("values_range") or not item["name"] for item in series)
            ):
                notes.append(
                    f"Sheet {entry['name']!r} has a chart this tool can't rebuild; saving the "
                    "workbook again with make_owl_file leaves it out."
                )
                continue
            rebuilt = {
                "chart": chart["chart"],
                "categories": ranges.pop(),
                "series": [
                    {"name": item["name"], "values": item["values_range"]} for item in series
                ],
            }
            for key in ("title", "x_title", "y_title", "number_format", "anchor"):
                if chart.get(key):
                    rebuilt[key] = chart[key]
            charts.append(rebuilt)
        if charts:
            entry["charts"] = charts
    return {"sheets": sheets}, notes


def _read_document(path: Path) -> str:
    from docx import Document
    from docx.table import Table

    from .office.word import has_heading_row, is_rule

    parser = _word_parser()

    def linked(runs) -> str:
        parts = []
        for url, words in groupby(runs, key=lambda run: run.url):
            shown = "".join(run.text for run in words)
            # An address with brackets or spaces would end the link early without the angle ones.
            target = f"<{url}>" if re.search(r"[()\s]", url) else url
            # An address written on its own is a link without any signs.
            bare = not url or url in (shown, f"http://{shown}")
            parts.append(shown if bare else f"[{shown}]({target})")
        return "".join(parts)

    def marked(shown: str, sign: str) -> str:
        """Signs only count right beside a word, so the space around it stays outside them."""
        words = shown.strip()
        return shown.replace(words, f"{sign}{words}{sign}", 1) if words and sign else shown

    def runs(paragraph, *, header: bool = False) -> str:
        found = _word_runs(paragraph)
        shown = ""
        for bold, part in groupby(found, key=lambda run: run.bold and not header):
            inside = "".join(
                marked(linked(words), "*" * italic)
                for italic, words in groupby(part, key=lambda run: run.italic)
            )
            shown += marked(inside, "**" * bold)
        plain = linked(found)
        # Beside some signs a star is only a star: better without bold than with stars in the text.
        read = _word_line(parser, shown.replace("\n", "<br>")).text if shown != plain else ""
        return shown if read == "".join(run.text for run in found) else plain

    lines = []
    # Bullets below a numbered line belong to it only from the end of its number on.
    number = 0
    first = None
    for block in Document(path).iter_inner_content():
        if isinstance(block, Table):
            number = 0
            heading = has_heading_row(block)
            rows = [
                [
                    # A line of its own would end the table where it is saved again.
                    "\n".join(runs(p, header=heading and index == 0) for p in cell.paragraphs)
                    .replace("|", "\\|")
                    .replace("\n", "<br>")
                    for cell in row.cells
                ]
                for index, row in enumerate(block.rows)
            ]
            if rows:
                if not heading:
                    rows.insert(0, [""] * len(rows[0]))
                lines.append("| " + " | ".join(rows[0]) + " |")
                lines.append("|" + " --- |" * len(rows[0]))
                lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
            continue
        style = block.style.name if block.style is not None else ""
        level = re.fullmatch(r"Heading ([1-6])", style)
        if level:
            lines.append("#" * int(level[1]) + " " + runs(block, header=True))
            number = 0
        elif bullet := re.fullmatch(r"List Bullet(?: ([23]))?", style):
            depth = int(bullet[1] or 1)
            first = first or depth
            indent = 2 * (depth - 1)
            if number and depth >= first > 1:
                indent = number + 2 * (depth - first)
            lines.append(" " * indent + "- " + runs(block))
        elif is_rule(block):
            # Right below a line of text, dashes would make it a heading.
            lines.append("***" if lines and lines[-1].strip() else "---")
        else:
            lines.append(runs(block))
            if block.text.strip():
                number = len(_NUMBER.match(block.text)[0])
                first = None
    return "\n".join(lines)


def _read_pdf(path: Path) -> str:
    import pypdfium2

    pages = []
    with closing(pypdfium2.PdfDocument(path)) as pdf:
        for index in range(len(pdf)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as text:
                # The page number at the foot is no part of the text.
                number = text.get_text_bounded(top=45).strip() == str(index + 1)
                words = text.get_text_bounded(bottom=45) if number else text.get_text_range()
                pages.append(words.replace("\r\n", "\n").strip())
    return "\n\n".join(pages)


def _bounded(result: dict, key: str) -> bool:
    """Shorten a read so it fits one tool result; whether everything was kept."""
    if key == "text":
        text = result["text"]
        if len(text) <= READ_BYTES // 2:
            return True
        result["text"] = text[: READ_BYTES // 2]
        return False
    tables = result["sheets"] if key == "sheets" else [result]
    complete = True
    for table in tables:
        if len(table["rows"]) > READ_ROWS + 1:
            table["rows"] = table["rows"][: READ_ROWS + 1]
            complete = False
    limit = READ_ROWS
    while len(json.dumps(result, ensure_ascii=False, default=str)) > READ_BYTES and limit > 1:
        limit //= 2
        for table in tables:
            if len(table["rows"]) > limit + 1:
                table["rows"] = table["rows"][: limit + 1]
                complete = False
    return complete


def read_output(
    root: Path, owl_id: str, *, name: object = None, path: object = None, whole: bool = False
) -> dict:
    """Open one of this owl's saved files, in the shape make_owl_file takes to save it again: as
    much of it as fits one tool result, or the whole of it."""
    if not _given(name) and not _given(path):
        files = [
            {
                "name": item.name,
                "path": relative,
                "savedAt": datetime.fromtimestamp(item.stat().st_mtime, UTC).isoformat(
                    timespec="seconds"
                ),
            }
            for relative, item in owl_outputs(root, owl_id, limit=30)
        ]
        return {"read": True, "files": files}
    relative, file = _earlier_output(root, owl_id, name=name, path=path)
    info = file.stat()
    if info.st_size > MAX_BYTES:
        raise OutputError("The file is larger than 25 MB.")
    suffix = file.suffix.lower()
    result: dict = {
        "read": True,
        "name": file.name,
        "path": relative,
        "savedAt": datetime.fromtimestamp(info.st_mtime, UTC).isoformat(timespec="seconds"),
    }
    copies = [
        item[0]
        for item in owl_outputs(root, owl_id)
        if _folded(item[1].name) == _folded(file.name) and item[0] != relative
    ]
    notes: list[str] = []
    try:
        if suffix == ".xlsx":
            content, notes = _read_workbook(file.read_bytes())
            result.update(content)
            key = "sheets"
        elif suffix == ".csv":
            with file.open(newline="", encoding="utf-8-sig") as source:
                result.update(_read_csv(source))
            key = "rows"
        elif suffix == ".docx":
            from docx import Document

            result["text"] = _read_document(file)
            if style := _read_word_style(Document(file)):
                result["style"] = style
            key = "text"
        elif suffix == ".pdf":
            result["text"] = _read_pdf(file)
            notes.append(
                "This is the PDF's bare text. Saving it again lays the pages out anew, so write "
                "its headings, lists, tables and bold words as Markdown, or they are lost."
            )
            key = "text"
        elif suffix in _TEXT_FORMATS:
            text = file.read_bytes().decode("utf-8")
            result["text"] = "\n".join(unfolded(text)) if suffix in _BLOCK_FILES else text
            key = "text"
        else:
            raise OutputError(
                "This file is a picture or another kind of file that can't be read as content here."
            )
    except OutputError:
        raise
    except CooperativeCancellationError:
        raise
    except Exception as exc:
        raise OutputError("The saved file couldn't be opened.") from exc
    if not whole and not _bounded(result, key):
        result["complete"] = False
        notes.append(
            "Only the first part is shown. The file is too large to change in one step with "
            "make_owl_file."
            if key == "text"
            else "Only the first rows are shown. make_owl_file can add columns or rows to such a "
            "long list, but not change values in it."
        )
    if copies:
        result["otherCopies"] = copies[:10]
        notes.append("Other copies share this name; path picks one exactly.")
    if notes:
        result["notes"] = notes
    return result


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


def _named_with_type(name: str, spec: dict) -> str:
    """The name with the type its content or path gives, where the name has none."""
    try:
        output_format(Path(name).suffix.lower(), image=True)
        return name
    except OutputError:
        pass
    if _given(spec.get("sheets")):
        return safe_name(f"{name}.xlsx")
    if _given(spec.get("rows")):
        return safe_name(f"{name}.csv")
    path = spec.get("path")
    suffix = Path(path).suffix if isinstance(path, str) else ""
    try:
        output_format(suffix.lower(), image=True)
    except OutputError:
        raise OutputError(
            "End the name with the file's type, such as .xlsx, .docx, .pdf or .txt."
        ) from None
    return safe_name(name + suffix)


def _replace_target(
    root: Path, owl_id: str, name: str, path: object, today: Path
) -> tuple[str, Path] | None:
    """The saved file a replacement overwrites: the copy at path, today's file with this name,
    or this owl's newest earlier file with this name; None when there is none."""
    if _given(path):
        relative, file = _earlier_output(root, owl_id, name=None, path=path)
        if file.name != name:
            raise OutputError("Give the same name as the copy at path to replace it.")
        return relative, file
    current = today / name
    try:
        current.lstat()
    except FileNotFoundError:
        return next((item for item in owl_outputs(root, owl_id) if item[1].name == name), None)
    return f"{owl_id}/{today.name}/{name}", current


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
    name = _named_with_type(safe_name(spec.get("name")), spec)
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
    content = (
        "sheets"
        if suffix == ".xlsx"
        else "rows"
        if suffix == ".csv"
        else "imageFrom"
        if image and kind == "image"
        else "text"
    )
    styled = (
        ("style",) if suffix in {".docx", ".pdf"} else ("decimalComma",) if suffix == ".csv" else ()
    )
    misplaced, place = (), ""
    if suffix == ".xlsx":
        spec = in_their_sheets(spec)
        misplaced = _IN_A_SHEET
        place = (
            'inside the sheet it is for: {"sheets": [{"name": "…", "rows": […], "formats": '
            '{"a heading of this sheet": "0.00"}, "charts": […]}]}.'
        )
    elif suffix in {".docx", ".pdf"}:
        spec = _in_the_style(spec)
        misplaced = _STYLE_SETTINGS
        place = (
            'inside style, for the title, the headings or the body: {"style": {"body": '
            '{"size": 12, "align": "justify"}}}.'
        )
    _only_fields(
        spec,
        ("name", "summary", "replace", "path", content, *styled),
        f"A {suffix} file",
        f"It takes name, summary{f', {styled[0]}' if styled else ''} and {content}, and replace (with path) to overwrite an "
        "earlier copy.",
        misplaced,
        place,
    )
    replacing = spec.get("replace") is True
    # Saved copies are in a folder each; a path without one only says the name again.
    if _given(spec.get("path")) and not replacing and "/" in str(spec["path"]):
        raise OutputError("path picks an earlier copy to replace; use it with replace.")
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

    _owl_folder(root, owl_id)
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
        final_path = (relative_folder / name).as_posix()
        if replacing:
            target = _replace_target(root, owl_id, name, spec.get("path"), folder)
            if target is not None:
                final_path, actual = target
                before = actual.lstat()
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
                replace_file(path, actual)
                final_name = name
            else:
                checkpoint()
                os.link(path, folder / name)
                final_name = name
        else:
            for index in range(1, 10_001):
                final_name = name if index == 1 else numbered_name(name, index)
                checkpoint()
                try:
                    os.link(path, folder / final_name)
                except FileExistsError:
                    continue
                final_path = (relative_folder / final_name).as_posix()
                break
            else:
                raise OutputError("I couldn't find an unused name for the file.")
    # The summary stays as the owl wrote it, in the person's language: it is what the file card shows.
    return {
        "artifactId": f"{uuid4().hex}.{digest}",
        "name": final_name,
        "mime": mime,
        "kind": kind,
        "sizeBytes": size,
        "path": final_path,
        "summary": summary,
        "verified": True,
        "preview": preview,
    }
