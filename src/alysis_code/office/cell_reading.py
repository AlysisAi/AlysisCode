"""Read the cells of a workbook of any length, part by part, or save them as a CSV file.

Inspecting a workbook shows its structure and its first cells. This reads the rest: a range at a
time, saying which range comes next, without loading the workbook as a whole. The caller has
already bounded the package (see ``office/__main__.py``).
"""

from __future__ import annotations

import csv
import io
import json
import re
import warnings
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, time, timedelta
from pathlib import Path

MAX_PART_JSON = 24_000
MAX_CELL_TEXT = 512
_LAST_ROW, _LAST_COLUMN = 1_048_576, 16_384
_RANGE = re.compile(
    r"\$?[A-Za-z]{1,3}\$?[0-9]+(?::\$?[A-Za-z]{1,3}\$?[0-9]+)?"
    r"|\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}|\$?[0-9]+:\$?[0-9]+"
)
NOTE = (
    "Each row gives its number and its filled cells by column letter: {row: 2, E: 5} is E2. A formula "
    "shows the result saved with the file, which may be out of date. A number shown digit by digit, "
    "such as a postcode, comes as {value: 1067, shown: '01067'}. next_cells, when given, is "
    "what is left: call inspect again with cells set to it. To add up or compare many rows, set "
    "output to a new .csv file, which gets the whole range, and calculate from that file."
)


@contextmanager
def _open(data: bytes, *, saved_results: bool):
    from openpyxl import load_workbook

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # features this reading does not need
        book = load_workbook(
            io.BytesIO(data), read_only=True, data_only=saved_results, keep_links=False
        )
    try:
        for sheet in book.worksheets:
            sheet.reset_dimensions()  # the stored size can be wrong or missing
        yield book
    finally:
        book.close()


def _target(book, cells: str) -> tuple[str, tuple[int, int, int | None, int | None]]:
    """The worksheet and the (row, column, last row, last column) that ``cells`` names."""
    from openpyxl.utils.cell import range_boundaries

    names = [sheet.title for sheet in book.worksheets]
    wanted = cells.strip()
    named, separator, area = wanted.rpartition("!")
    if not separator:
        # Just a sheet, or just a range where there is no doubt about the sheet.
        named, area = ("", wanted) if _RANGE.fullmatch(wanted) else (wanted, "")
        if wanted in names:
            named, area = wanted, ""
    if len(named) > 1 and named[0] == named[-1] == "'":
        named = named[1:-1].replace("''", "'")
    if not named and len(names) == 1:
        named = names[0]
    if named not in names:
        found = [name for name in names if name.casefold() == named.casefold()]
        if len(found) != 1:
            raise ValueError(
                "cells must name one of the workbook's sheets, for example "
                f'"{names[0]}!A1:D200". Its sheets: {", ".join(names)}.'
            )
        named = found[0]
    if not area:
        return named, (1, 1, None, None)
    if not _RANGE.fullmatch(area):
        raise ValueError('cells must end in a range such as "A1:D200", "B:D" or "200:400".')
    left, top, right, bottom = range_boundaries(area.upper())
    left, top = left or 1, top or 1
    right, bottom = right or _LAST_COLUMN, bottom or _LAST_ROW
    if not (1 <= left <= right <= _LAST_COLUMN and 1 <= top <= bottom <= _LAST_ROW):
        raise ValueError("cells must be an increasing range inside a worksheet.")
    return named, (
        top,
        left,
        None if bottom == _LAST_ROW else bottom,
        None if right == _LAST_COLUMN else right,
    )


_BETWEEN_DIGITS = " -()/"


class _Code(int):
    """A whole number that its cell shows digit by digit, such as a postcode or a tax number."""

    shown: str
    # What a file of values holds: without the words beside an amount, which is calculated with.
    plain: str


def _code(value: object, number_format: str) -> _Code | None:
    """The number when its format has only digits and what stands between or beside them, and
    shows more than the number itself."""
    from .sheets import _FORMAT_LITERAL

    if type(value) is not int or value < 0 or "00" not in number_format:
        return None
    pattern: list[str | None] = []  # None is a digit
    own_look_of_zero = _FORMAT_LITERAL.sub("", number_format).count(";") > 1
    for part in re.finditer(rf"{_FORMAT_LITERAL.pattern}|.", number_format, re.DOTALL):
        text = part[0]
        if text == ";":
            break  # What follows is for negative numbers, zero and text.
        if text == "0":
            pattern.append(None)
        elif text[0] in '"\\':
            pattern.append(text.strip('"') if text[0] == '"' else text[1:])
        elif text.startswith("[$-"):
            continue  # The language of the format.
        elif text in _BETWEEN_DIGITS and text != "/":  # By itself it makes a fraction.
            pattern.append(text)
        else:
            return None
    digits = pattern.count(None)
    figures = str(value).zfill(digits)
    words = any(text and text.strip(_BETWEEN_DIGITS) for text in pattern)
    if (words and figures == str(value)) or (value == 0 and own_look_of_zero):
        return None
    # The first digit of the format takes all that a longer number has more.
    rest = iter([figures[: len(figures) - digits + 1], *figures[len(figures) - digits + 1 :]])
    shown = "".join(next(rest) if text is None else text for text in pattern)
    if shown == str(value):
        return None
    number = _Code(value)
    number.shown, number.plain = shown, figures if words else shown
    return number


def _saved(cell):
    """A cell's saved value. A formula's empty text is a result too, not a missing one."""
    value = cell.value
    if value is None:
        return "" if cell.data_type in ("s", "str") else None
    code = _code(value, cell.number_format or "")
    return value if code is None else code


def _rows(data: bytes, cells: str) -> Iterator:
    """First the sheet name and its area, then (row number, values, formulas)."""
    with _open(data, saved_results=True) as saved, _open(data, saved_results=False) as written:
        name, area = _target(saved, cells)
        yield name, area
        top, left, bottom, right = area
        bounds = {"min_row": top, "min_col": left, "max_row": bottom, "max_col": right}
        both = zip(
            saved[name].iter_rows(**bounds),
            written[name].iter_rows(values_only=True, **bounds),
            strict=False,
        )
        for number, (values, formulas) in enumerate(both, top):
            yield number, [_saved(cell) for cell in values], formulas


def _is_formula(written, saved) -> bool:
    if isinstance(written, str):
        return written.startswith("=") and written != saved
    return hasattr(written, "ref")  # an array or a data-table formula


def _shown(saved, written):
    from .sheets import _json_value

    value = _json_value(saved)
    if isinstance(saved, _Code):
        value = {"value": int(saved), "shown": saved.shown}
    elif isinstance(value, str) and len(value) > MAX_CELL_TEXT:
        value = value[:MAX_CELL_TEXT] + " [cut]"
    if _is_formula(written, saved):
        text = written if isinstance(written, str) else getattr(written, "text", None)
        return {"formula": str(text or "array formula")[:MAX_CELL_TEXT], "saved_result": value}
    return value


def read_part(data: bytes, cells: str, *, check: Callable[[], None] = lambda: None) -> dict:
    """The rows of ``cells`` that fit one answer, and the range that is left."""
    from openpyxl.utils import get_column_letter

    found = _rows(data, cells)
    name, (_top, left, bottom, right) = next(found)
    rows: list[dict] = []
    size, following = 0, None
    for number, values, formulas in found:
        check()
        # Each value carries its column. Counted along a list, a column is easily one off.
        shown = {
            get_column_letter(column): value
            for column, (saved, written) in enumerate(zip(values, formulas, strict=False), left)
            if (value := _shown(saved, written)) is not None
        }
        if not shown:
            continue
        added = len(json.dumps(shown, ensure_ascii=False)) + 10
        if size + added > MAX_PART_JSON:
            if not rows:
                raise ValueError(
                    f"Row {number} is too wide for one read. Ask for fewer columns, for example "
                    f'"{name}!{get_column_letter(left)}{number}:'
                    f'{get_column_letter(min(left + 19, _LAST_COLUMN))}{number}".'
                )
            following = number
            break
        rows.append({"row": number, **shown})
        size += added
    found.close()
    result = {"sheet": name, "rows": rows, "note": NOTE}
    if following:
        last_column = get_column_letter(right or _LAST_COLUMN)
        result["next_cells"] = (
            f"{name}!{get_column_letter(left)}{following}:{last_column}{bottom or _LAST_ROW}"
        )
    return result


def copied_rows(data: bytes, cells: str, *, check: Callable[[], None] = lambda: None) -> list[list]:
    """The cells as rows of a workbook spec: values, with the formats that make dates dates."""
    from .sheets import MAX_CELLS, MAX_ROWS

    rows: list[list] = []
    count = 0
    with _open(data, saved_results=True) as saved, _open(data, saved_results=False) as written:
        name, (top, left, bottom, right) = _target(saved, cells)
        bounds = {"min_row": top, "min_col": left, "max_row": bottom, "max_col": right}
        both = zip(
            saved[name].iter_rows(**bounds),
            written[name].iter_rows(values_only=True, **bounds),
            strict=False,
        )
        for number, (found, formulas) in enumerate(both, top):
            check()
            row = []
            for cell, formula in zip(found, formulas, strict=False):
                if _saved(cell) is None and _is_formula(formula, None):
                    raise ValueError(
                        f"{name} row {number} has a formula without a saved result. Recalculate "
                        "that workbook to a new file first, and take the rows from there."
                    )
                row.append(_copied(cell))
            while row and row[-1] is None:
                row.pop()
            rows.append(row)
            count += len(row)
            if row and (len(rows) > MAX_ROWS or count > MAX_CELLS):
                raise ValueError(
                    f"rows_from can bring in at most {MAX_ROWS} rows and {MAX_CELLS} cells. "
                    "Name a smaller range."
                )
    while rows and not rows[-1]:
        rows.pop()
    if not rows:
        raise ValueError(f"rows_from found no filled cells in {cells}.")
    return rows


def _copied(cell):
    value = cell.value
    if value is None:
        return None
    shown_as = cell.number_format or "General"
    if isinstance(value, timedelta):
        value = value.total_seconds() / 86_400
    elif isinstance(value, (date, time)):
        value = value.isoformat()
    if shown_as == "General" or len(shown_as) > 128:
        return value
    return {"value": value, "format": {"number_format": shown_as}}


def save_csv(
    data: bytes, cells: str, output: Path, *, check: Callable[[], None] = lambda: None
) -> dict:
    """Write every row of ``cells`` to a new UTF-8 CSV file."""
    from .sheets import _json_value

    found = _rows(data, cells)
    name, _area = next(found)
    written_rows = missing = blank = 0
    output.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with output.open("x", encoding="utf-8", newline="") as stream:
            created = True
            writer = csv.writer(stream)
            for _number, values, formulas in found:
                check()
                if all(value is None for value in formulas):
                    blank += 1  # kept only between rows, so the end of a sheet adds nothing
                    continue
                for _ in range(blank):
                    writer.writerow([])
                written_rows += blank + 1
                blank = 0
                missing += sum(
                    saved is None and _is_formula(formula, saved)
                    for saved, formula in zip(values, formulas, strict=False)
                )
                plain = (
                    value.plain if isinstance(value, _Code) else _json_value(value)
                    for value in values
                )
                writer.writerow("" if value is None else value for value in plain)
    except BaseException:
        if created:
            output.unlink(missing_ok=True)
        raise
    return {
        "sheet": name,
        "csv_rows": written_rows,
        **({"formulas_without_a_saved_result": missing} if missing else {}),
        "note": "UTF-8, comma-separated, dates as YYYY-MM-DD, postcodes and other codes with the "
        "zeros and dashes they are shown with. Formulas are given as their saved results.",
    }


def overview(data: bytes, reason: str) -> dict:
    """What a workbook beyond the editing limits holds: its sheets, their sizes and first cells."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # The check that found the size stopped there, before it had seen every part.
        for part in archive.namelist():
            raw = archive.read(part).upper() if part.endswith((".xml", ".rels")) else b""
            if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
                raise ValueError("Workbook XML must not contain DTDs or entities")
    sheets = []
    with _open(data, saved_results=False) as book:
        for sheet in book.worksheets:
            last_row = last_column = count = 0
            for number, values in enumerate(sheet.iter_rows(values_only=True), 1):
                filled = [column for column, value in enumerate(values, 1) if value is not None]
                if filled:
                    last_row, last_column = number, max(last_column, filled[-1])
                    count += len(filled)
            sheets.append(
                {
                    "name": sheet.title,
                    "rows": last_row,
                    "columns": last_column,
                    "cell_count": count,
                }
            )
    first = next((sheet["name"] for sheet in sheets if sheet["cell_count"]), None)
    return {
        "format": "xlsx",
        "status": "inspected",
        "sheet_count": len(sheets),
        "sheets": sheets,
        "editable": False,
        "edit_blockers": [reason],
        "reading": "This workbook is too large to edit here, but every cell can be read with cells.",
        **({"first_cells": read_part(data, f"{first}!1:{_LAST_ROW}")} if first else {}),
    }
