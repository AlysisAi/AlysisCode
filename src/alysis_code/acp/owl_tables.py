"""The rows of a CSV as an owl's tools need them: amounts, dates, and whole sheets."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ..owls_artifacts import OutputError

_GROUPED = r"[1-9]\d{{0,2}}(?:{0}\d{{3}})+"
_AMOUNT = re.compile(
    r"([+\-−]?)\s*([^\W\d_]{1,3}\.?|[^\w\s.,+\-−()%])?\s*([+\-−]?)"
    r"(\d(?:[\d.,'’\s]*\d)?)\s*([^\W\d_]{1,3}\.?|[^\w\s.,+\-−()%])?"
)
_SPACED_AMOUNT = re.compile(_GROUPED.format(r"[\s'’]") + r"(?:[.,]\d+)?")
_DOT_AMOUNT = re.compile(rf"(?:{_GROUPED.format(',')}|\d+)(?:\.\d+)?")
_COMMA_AMOUNT = re.compile(rf"(?:{_GROUPED.format('[.]')}|\d+)(?:,\d+)?")
_PERCENT = re.compile(r"[+\-−]?\s*\d[\d.,]*\s*%")
_HOURS = re.compile(r"([\-−]?)(\d{1,5}):([0-5]\d)(?::([0-5]\d))?")
_YEAR_FIRST = re.compile(r"(\d{4})([-/.]?)(\d{1,2})\2(\d{1,2})(?:[T\s,].*)?")
_DAY = re.compile(r"\d{4}([-/.])\d{1,2}\1\d{1,2}|\d{1,2}([-/.])\d{1,2}\2(?:\d{4}|\d{2})")
# 12,- and 12,-- are whole amounts.
_NO_CENTS = re.compile(r"(?<=\d)[.,][-–—]{1,2}(?=\s|$)")
_YEAR_LAST = re.compile(r"(\d{1,2})([-/.])(\d{1,2})\2(\d{4}|\d{2})(?:[T\s,].*)?")


def _amount(cell: str) -> re.Match | None:
    """An amount's parts. Bookkeeping exports write less than nothing as 20,00- or (20,00) too."""
    text = _NO_CENTS.sub("", cell.strip())
    if text[:1] == "(" and text[-1:] == ")":
        text = f"-{text[1:-1].strip()}"
    elif text[-1:] in {"-", "−"}:
        text = f"-{text[:-1].strip()}"
    return _AMOUNT.fullmatch(text)


def no_amount(cell: str) -> bool:
    return cell.strip() in {"", "-", "−", "–", "—"}


def hours(cells: list[str]) -> list[Decimal] | None:
    """A column of working hours such as 7:30, in hours; None for any other column."""
    read = []
    for cell in cells:
        if no_amount(cell):
            read.append(Decimal(0))
        elif found := _HOURS.fullmatch(cell.strip()):
            whole, minutes, seconds = (int(part or 0) for part in found.groups()[1:])
            worked = whole + Decimal(minutes * 60 + seconds) / 3600
            read.append(-worked if found[1] else worked)
        else:
            return None
    return read if any(":" in cell for cell in cells) else None


def amounts(cells: list[str], column: str) -> list[Decimal]:
    """A column's numbers, with one currency at most, and an empty cell or a dash as nothing.

    How the whole column is written decides what its commas and dots are; 1,234 alone may be
    either, and is never guessed."""
    numbers, marks = [], set()
    for cell in cells:
        found = _amount("0" if no_amount(cell) else cell)
        if not found or (found[1] and found[3]) or (found[2] and found[5]):
            raise OutputError(f"Column {column!r} holds {cell[:80]!r}, which is not a number.")
        number = found[4]
        if _SPACED_AMOUNT.fullmatch(number):
            number = re.sub(r"[\s'’]", "", number)
        numbers.append(("-" if (found[1] or found[3]) in {"-", "−"} else "", number))
        marks.update(mark for mark in (found[2], found[5]) if mark)
    if len(marks) > 1:
        raise OutputError(
            f"Column {column!r} mixes {', '.join(sorted(marks)[:5])}. Add up each on its own."
        )
    readings = [
        [Decimal(sign + number.replace(group, "").replace(point, ".")) for sign, number in numbers]
        for pattern, group, point in ((_DOT_AMOUNT, ",", "."), (_COMMA_AMOUNT, ".", ","))
        if all(pattern.fullmatch(number) for _, number in numbers)
    ]
    if not readings:
        raise OutputError(f"The numbers in column {column!r} are not all written the same way.")
    if readings[0] != readings[-1]:
        example = next(number for _, number in numbers if not number.isdigit())
        raise OutputError(
            f"{example} in column {column!r} may have thousands or decimals. Ask the person which."
        )
    return readings[0]


def is_date(cell: str) -> bool:
    return bool(_YEAR_FIRST.fullmatch(cell.strip()) or _YEAR_LAST.fullmatch(cell.strip()))


def dates(cells: list[str], column: str) -> list[date | None]:
    """A column's dates, None where there is none. Whether 03/04 is in March or in April is read
    from the other dates of the column, never guessed."""
    found_dates = []
    for cell in cells:
        text = cell.strip()
        if not text:
            found_dates.append(None)
        elif found := _YEAR_FIRST.fullmatch(text):
            found_dates.append((int(found[1]), int(found[3]), int(found[4]), "year"))
        elif found := _YEAR_LAST.fullmatch(text):
            year = int(found[4]) if len(found[4]) == 4 else 2000 + int(found[4])
            found_dates.append((year, int(found[1]), int(found[3]), found[2]))
        else:
            raise OutputError(f"Column {column!r} holds {cell[:80]!r}, which is not a date.")
    open_order = [found for found in found_dates if found and found[3] in "/-"]
    day_first = any(first > 12 for _, first, _, _ in open_order)
    if open_order and day_first == any(second > 12 for _, _, second, _ in open_order):
        raise OutputError(f"Column {column!r} may have the day or the month first. Ask the person.")
    result: list[date | None] = []
    for cell, found_date in zip(cells, found_dates, strict=True):
        if found_date is None:
            result.append(None)
            continue
        year, month, day, order = found_date
        if order == "." or (order != "year" and day_first):
            month, day = day, month
        try:
            result.append(date(year, month, day))
        except ValueError:
            raise OutputError(
                f"Column {column!r} holds {cell[:80]!r}, which is not a date."
            ) from None
    return result


def _date_format(written: list[str], read: list[date | None]) -> str:
    """The format in which a spreadsheet shows a column's dates as the list wrote them."""
    parts = [re.split(r"([-/.])", cell) for cell in written]
    separators = {part[1] for part in parts}
    if len(separators) > 1 or any(len(part[0]) == 4 for part in parts):
        separator = separators.pop() if len(separators) == 1 else "-"
        return separator.join(("yyyy", "mm", "dd"))
    day_first = all(
        int(part[0]) == day.day for part, day in zip(parts, filter(None, read), strict=True)
    )
    short = any(len(part[at]) == 1 for part in parts for at in (0, 2))
    day, month = ("d", "m") if short else ("dd", "mm")
    year = "yy" if any(len(part[4]) == 2 for part in parts) else "yyyy"
    return separators.pop().join((day, month, year) if day_first else (month, day, year))


def _typed(cells: list[str], column: str) -> tuple[list, str | None]:
    """A column's cells as a spreadsheet should hold them, and their number format.

    Codes stay text: digits after a leading zero, more digits than a number keeps, or letters that
    are no currency."""
    filled = [cell.strip() for cell in cells if cell.strip()]
    if filled and all(_DAY.fullmatch(cell) for cell in filled):
        found = dates(cells, column)
        return [day and day.isoformat() for day in found], _date_format(filled, found)
    if filled and all(_PERCENT.fullmatch(cell) for cell in filled):
        return _percentages(cells, column)
    # Without decimals anywhere, (1) and 12- are more likely codes than less than nothing.
    read_as = _amount if any(re.search(r"[.,]\d", cell) for cell in filled) else _AMOUNT.fullmatch
    numbers = {cell: match for cell in filled if (match := read_as(cell))}
    other = [cell for cell in filled if cell not in numbers]
    if (
        not numbers
        or any(any(char.isdigit() for char in cell) for cell in other)
        or len(other) > len(filled) / 5
        or any(
            re.match(r"0\d", match[4])
            or sum(char.isdigit() for char in cell) > 15
            or not _is_currency(cell, match)
            for cell, match in numbers.items()
        )
    ):
        return _texts(cells), None
    read = amounts([cell if cell.strip() in numbers else "" for cell in cells], column)
    values = [
        (int(number) if number == int(number) else float(number))
        if cell.strip() in numbers
        else cell.strip() or None
        for cell, number in zip(cells, read, strict=True)
    ]
    mark = next((mark for match in numbers.values() if (mark := match[2] or match[5])), None)
    decimals = max(-number.as_tuple().exponent for number in read)
    if other or (not mark and decimals not in (0, 2)):
        return values, None
    if mark:
        return values, f'#,##0.00 "{mark}"'
    grouped = any(not match[4].isdigit() for match in numbers.values())
    return values, "#,##0.00" if decimals else "#,##0" if grouped else None


def _percentages(cells: list[str], column: str) -> tuple[list, str]:
    read = amounts([cell.replace("%", "") for cell in cells], column)
    decimals = max(-number.as_tuple().exponent for number in read)
    values = [
        float(number / 100) if cell.strip() else None
        for cell, number in zip(cells, read, strict=True)
    ]
    return values, f"0.{'0' * decimals}%" if decimals else "0%"


def _texts(cells: list[str]) -> list[str | None]:
    # The ' marks what looks like a formula as text, as it does in Excel.
    return [f"'{cell}" if cell.startswith("=") else cell or None for cell in cells]


def _is_currency(cell: str, match: re.Match) -> bool:
    mark = match[2] or match[5]
    if not mark or unicodedata.category(mark[0]) == "Sc":
        return True
    # CHF 12 or 12 EUR, and not a code such as A12.
    return bool(re.search(r"(?:^[A-Z]{3}\s|\s[A-Z]{3}$)", cell))


@dataclass
class Table:
    """What a sheet takes from another file: its headings and rows, and how they look."""

    header: list
    body: list[list]
    formats: dict[str, str] = field(default_factory=dict)
    charts: list[dict] = field(default_factory=list)
    #: Why a column of numbers or dates stayed text, by heading.
    left_as_text: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def table_from_csv(header: list[str], body: list[list[str]]) -> Table:
    table = Table(header, [])
    columns = []
    for at, heading in enumerate(header):
        cells = [row[at] for row in body]
        try:
            values, number_format = _typed(cells, heading)
        except OutputError as exc:
            values, number_format = _texts(cells), None
            table.left_as_text[heading] = str(exc)
        columns.append(values)
        if number_format:
            table.formats[heading] = number_format
    table.body = [list(row) for row in zip(*columns, strict=True)]
    return table


def table_from_saved(saved: dict, name: object) -> Table:
    """The rows of a file this owl saved: of the sheet with this name, or of its only one."""
    if rows := saved.get("rows"):
        return table_from_csv(*_header_and_rows(rows))
    sheets = saved.get("sheets")
    if not sheets:
        raise OutputError(f"{saved['name']} holds no rows. Name an attached CSV or a saved table.")
    named = [sheet for sheet in sheets if sheet["name"].casefold() == str(name).casefold()]
    if not named and len(sheets) > 1:
        names = ", ".join(sheet["name"] for sheet in sheets)
        raise OutputError(f"Give the sheet the name of the one to take rows from: {names}.")
    sheet = (named or sheets)[0]
    header, body = _header_and_rows(sheet["rows"])
    return Table(
        header,
        body,
        dict(sheet.get("formats") or {}),
        list(sheet.get("charts") or []),
        notes=[note for note in saved.get("notes", ()) if repr(sheet["name"]) in note],
    )


def _header_and_rows(rows: list[list]) -> tuple[list, list[list]]:
    return rows[0], rows[1:]


def _is_formula(cell: object) -> bool:
    return isinstance(cell, dict) and "formula" in cell


def _rows_of_data(body: list[list]) -> int:
    """How many rows stand above the totals: the last ones that add up a range of cells."""
    count = len(body)
    while count and any(_is_formula(cell) and ":" in cell["formula"] for cell in body[count - 1]):
        count -= 1
    return count


def _copied_down(heading: str, formula: object, count: int) -> list[dict]:
    from openpyxl.formula.tokenizer import TokenizerError
    from openpyxl.formula.translate import Translator

    if not isinstance(formula, str) or not formula.startswith("="):
        raise OutputError(f"Give the formula of {heading!r} for row 2, such as =C2*1.2.")
    try:
        row_2 = Translator(formula, origin="A2")
        return [{"formula": row_2.translate_formula(f"A{row}")} for row in range(2, count + 2)]
    except (TokenizerError, ValueError) as exc:
        raise OutputError(f"{formula[:80]} can't be copied down as a formula: {exc}") from None


_ONE_COLUMN = re.compile(r"\$?([A-Z]{1,3})\$?\d+:\$?([A-Z]{1,3})\$?\d+")


def _totals_in_place(headings: list, row: list) -> None:
    """Refuse a total that stands beside the column it adds up, with its label in that column."""
    from openpyxl.utils import column_index_from_string

    for at, cell in enumerate(row):
        formula = cell["formula"] if _is_formula(cell) else cell
        if not isinstance(formula, str) or not formula.startswith("="):
            continue
        formula = formula.upper()
        columns = {name for pair in _ONE_COLUMN.findall(formula) for name in pair}
        if len(columns) != 1 or "COUNT" in formula:  # A count is no amount of its column.
            continue
        own = column_index_from_string(columns.pop()) - 1
        # Beside the first column is right: no cell is left before it for the label.
        if own not in (0, at) and own < min(len(headings), len(row)) and isinstance(row[own], str):
            raise OutputError(
                f"The row {row[own][:40]!r} is out of place: its total of {headings[own]!r} has to "
                f"be cell {own + 1} of the row, and its label a cell before it."
            )


def _sheet_with(sheet: dict, table: Table) -> dict:
    formats = sheet.get("formats") or {}
    added = sheet.get("column_formulas") or {}
    below = sheet.get("rows") or []
    if not isinstance(formats, dict) or not isinstance(added, dict) or not isinstance(below, list):
        raise OutputError(
            "Beside rows_from, give formats and column_formulas by heading, and rows as a list."
        )
    if below and not any(isinstance(row, list) for row in below):
        below = [below]  # A single row, given without the list around it.
    headings = list(table.header)
    body = [list(row) for row in table.body]
    count = _rows_of_data(body)
    for heading, formula in added.items():
        cells = _copied_down(heading, formula, count)
        if heading not in headings:
            headings.append(heading)
            for row in body:
                row.append(None)
        at = headings.index(heading)
        if any(row[at] is not None and not _is_formula(row[at]) for row in body[:count]):
            raise OutputError(
                f"{heading!r} is a column of the file already. Give the calculated one its own "
                "heading."
            )
        for row, cell in zip(body, cells, strict=False):
            row[at] = cell
    wanted = {}
    for key, number_format in formats.items():
        if key in table.left_as_text:
            raise OutputError(table.left_as_text[key])
        if not (key in headings and _shown_so(number_format, headings.index(key), body)):
            wanted[key] = number_format
    if below and below[0] == headings:
        below = below[1:]
    for row in below:
        if isinstance(row, list):
            _totals_in_place(headings, row)
    body.extend(
        [*row, *[None] * (len(headings) - len(row))] if isinstance(row, list) else row
        for row in below
    )
    kept = {
        key: value for key, value in sheet.items() if key not in ("rows_from", "column_formulas")
    }
    return {
        **kept,
        "rows": [headings, *body],
        "formats": {**table.formats, **wanted},
        "charts": sheet.get("charts") or table.charts,
    }


def _shown_so(number_format: object, at: int, body: list[list]) -> bool:
    """Whether a column of codes such as 0042 already looks as 0000 asks for."""
    return bool(
        isinstance(number_format, str)
        and re.fullmatch(r"@|00+", number_format)
        and all(row[at] is None or isinstance(row[at], str) for row in body)
    )


def _with_formats_beside(sheet: dict, table: Table, beside: object) -> dict:
    """The sheet with the formats that were given beside the sheets for its headings: what is
    asked for comes before what the file shows."""
    own, added = sheet.get("formats") or {}, sheet.get("column_formulas") or {}
    if not all(isinstance(given, dict) for given in (beside, own, added)):
        return sheet
    headings = {*table.header, *added}
    return {**sheet, "formats": {**{k: v for k, v in beside.items() if k in headings}, **own}}


def sheets_with_rows(args: dict, read: Callable[[str, object], Table]) -> tuple[dict, dict]:
    """The request with the rows of each file a sheet names, and what to tell the model of them."""
    sheets = args.get("sheets")
    if not isinstance(sheets, list) or not any(
        isinstance(sheet, dict) and sheet.get("rows_from") for sheet in sheets
    ):
        return args, {}
    made, taken, left, notes = [], {}, {}, []
    for sheet in sheets:
        if isinstance(sheet, dict) and (source := sheet.get("rows_from")):
            if not isinstance(source, str):
                raise OutputError("Give rows_from as the name of a file.")
            name = str(sheet.get("name"))
            table = read(source, name)
            sheet = _sheet_with(_with_formats_beside(sheet, table, args.get("formats")), table)
            taken[name] = len(table.body)
            if table.left_as_text:
                left[name] = table.left_as_text
            notes.extend(table.notes)
        made.append(sheet)
    return {**args, "sheets": made}, {
        "rows_taken": taken,
        **({"left_as_text": left} if left else {}),
        **({"not_taken": notes} if notes else {}),
    }
