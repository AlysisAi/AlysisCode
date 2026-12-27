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
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from datetime import time as dt_time
from itertools import islice
from pathlib import Path, PureWindowsPath
from unicodedata import category
from uuid import uuid4

from .bots.owl_data import payment_numbers
from .cancellation import CooperativeCancellationError
from .ide.protocol import redact_secrets
from .private_text import holds_private_text

MAX_BYTES = 25 * 1024 * 1024
MAX_SHEETS = 12
MAX_ROWS = 20
MAX_COLS = 8
MAX_PREVIEW_CELL = 120
MAX_PREVIEW_JSON = 60_000
MAX_CHARTS = 20
MAX_CHART_POINTS = 1000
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


def safe_content(value: str, *, program: bool = False) -> str:
    """What a person reads can speak of a password or share a link. A program sets values in ways
    that don't read as a sentence, so nothing in one may look like a password."""
    private = (
        redact_secrets(value) != value or _CREDENTIAL_VALUE.search(value)
        if program
        else holds_private_text(value)
    )
    if private or any(payment_numbers(value, include_repeated=True)):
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


_SHEET_FIELDS = ("name", "rows", "formats", "charts")
_SHEET_FORMATS = frozenset({"General", "0", "0.00", "0%", "#,##0", "#,##0.00", "yyyy-mm-dd"})
_CHART_ROWS = 18


def _given(value: object) -> bool:
    """Whether a field asks for something (models often send unused fields empty or false)."""
    return value is not None and value is not False and value not in ("", [], {})


def _only_fields(item: dict, allowed: Iterable[str], where: str, takes: str) -> None:
    """Refuse fields this file can't hold, so nothing asked for is dropped quietly."""
    extra = sorted(key for key, value in item.items() if key not in allowed and _given(value))
    if extra:
        names = ", ".join(str(key)[:40] for key in extra[:5])
        raise OutputError(f"{where} can't use {names}. {takes}")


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
                fmt, values = columns[column - 1]
                cells.append((row, column, values[row - 2], fmt))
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
    chart.width, chart.height = 16, 8.5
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
    pending = []
    names = set()
    for sheet in sheets:
        checkpoint()
        if not isinstance(sheet, dict):
            raise OutputError("Provide a name and rows for each sheet.")
        _only_fields(
            sheet, _SHEET_FIELDS, "A sheet", "Each sheet takes name, rows, formats and charts."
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
        formats = sheet.get("formats", {})
        if not isinstance(formats, dict) or set(formats) - set(rows[0]):
            raise OutputError("Match each column format to a column heading.")
        converted = []
        for header, column in (
            zip(rows[0], zip(*rows[1:], strict=True), strict=True) if len(rows) > 1 else []
        ):
            fmt = formats.get(header, "General")
            if not isinstance(fmt, str) or not (fmt in _SHEET_FORMATS or _currency_symbol(fmt)):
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
        pending.extend(_sheet_charts(sheet.get("charts"), name, len(pending)))
    plans = _plan_charts(pending, prepared)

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
            for plan in plans:
                checkpoint()
                _add_chart(book, plan)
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
        finally:
            book.close()
        _check_charts(path.read_bytes(), plans)
        return _table_preview(previews)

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


def _text_content(spec: dict, *, program: bool = False) -> str:
    text = spec.get("text")
    if not isinstance(text, str) or not text.strip():
        raise OutputError("Provide the document text.")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise OutputError("The file is larger than 25 MB.")
    return safe_content(text, program=program)


def _text_file(spec: dict, suffix: str) -> tuple[Callable[[Path], None], Callable[[Path], dict]]:
    text = _text_content(spec, program=output_format(suffix)[0] == "code")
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

        from .office.word import add_table, set_text_direction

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
            set_text_direction(doc)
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
        raise OutputError(f"This owl has no saved file named {name}. Its recent files: {listing}.")
    return match


def _cell_value(value: object, number_format: str) -> object:
    if isinstance(value, datetime):
        if number_format == "yyyy-mm-dd" or value == datetime.combine(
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


def _read_workbook(data: bytes) -> tuple[dict, list[str]]:
    from openpyxl import load_workbook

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
            if formulas and values is None:
                values = load_workbook(
                    io.BytesIO(data), read_only=True, data_only=True, keep_links=False
                )
                notes.append(
                    "Formulas are read as their last calculated values; make_owl_file saves values."
                )
            cached = (
                [list(row) for row in values[sheet.title].iter_rows(max_col=256, max_row=len(rows))]
                if formulas
                else None
            )
            table = []
            for index, row in enumerate(rows):
                cells = list(row[:width]) + [None] * (width - len(row[:width]))
                line = []
                for column, cell in enumerate(cells):
                    fmt = getattr(cell, "number_format", "General") or "General"
                    value = getattr(cell, "value", None)
                    if cached is not None and getattr(cell, "data_type", "") == "f":
                        value = cached[index][column].value if column < len(cached[index]) else None
                    if index:
                        formats_seen.append((column, fmt, value))
                    line.append(_cell_value(value, fmt))
                table.append(line)
            formats = {}
            headers = table[0] if table else []
            for column, heading in enumerate(headers):
                used = {
                    fmt for col, fmt, value in formats_seen if col == column and value is not None
                }
                if len(used) == 1:
                    (fmt,) = used
                    if fmt != "General" and (fmt in _SHEET_FORMATS or _currency_symbol(fmt)):
                        formats[str(heading)] = fmt
            entry = {"name": sheet.title, "rows": table}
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

    def runs(paragraph, *, header: bool = False) -> str:
        parts = []
        for run in paragraph.runs:
            if run.text:
                parts.append(f"**{run.text}**" if run.bold and not header else run.text)
        return "".join(parts)

    lines = []
    for block in Document(path).iter_inner_content():
        if isinstance(block, Table):
            rows = [
                [
                    "\n".join(runs(p, header=index == 0) for p in cell.paragraphs).replace(
                        "|", "\\|"
                    )
                    for cell in row.cells
                ]
                for index, row in enumerate(block.rows)
            ]
            if rows:
                lines.append("| " + " | ".join(rows[0]) + " |")
                lines.append("|" + " --- |" * len(rows[0]))
                lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
            continue
        style = block.style.name if block.style is not None else ""
        level = re.fullmatch(r"Heading ([1-6])", style)
        if level:
            lines.append("#" * int(level[1]) + " " + runs(block, header=True))
        else:
            lines.append(runs(block))
    return "\n".join(lines)


def _read_pdf(path: Path) -> str:
    import pypdfium2

    pages = []
    with closing(pypdfium2.PdfDocument(path)) as pdf:
        for index in range(len(pdf)):
            with closing(pdf[index]) as page, closing(page.get_textpage()) as text:
                pages.append(text.get_text_range().replace("\r\n", "\n").strip())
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


def read_output(root: Path, owl_id: str, *, name: object = None, path: object = None) -> dict:
    """Open one of this owl's saved files, in the shape make_owl_file takes to save it again."""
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
                result["rows"] = list(islice(csv.reader(source), 100_001))
            key = "rows"
        elif suffix == ".docx":
            result["text"] = _read_document(file)
            key = "text"
        elif suffix == ".pdf":
            result["text"] = _read_pdf(file)
            notes.append("This is the PDF's text; saving it again lays the pages out anew.")
            key = "text"
        elif suffix in _TEXT_FORMATS:
            result["text"] = file.read_bytes().decode("utf-8")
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
    if not _bounded(result, key):
        result["complete"] = False
        notes.append(
            "Only the first part is shown. The file is too large to change in one step with "
            "make_owl_file."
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
    content = (
        "sheets"
        if suffix == ".xlsx"
        else "rows"
        if suffix == ".csv"
        else "imageFrom"
        if image and kind == "image"
        else "text"
    )
    _only_fields(
        spec,
        ("name", "summary", "replace", "path", content),
        f"A {suffix} file",
        f"It takes name, summary and {content}, and replace (with path) to overwrite an "
        "earlier copy.",
    )
    replacing = spec.get("replace") is True
    if _given(spec.get("path")) and not replacing:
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
                os.replace(path, actual)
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
