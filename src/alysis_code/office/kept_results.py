"""Which formulas of an edited workbook still have the result their own program saved.

A person's workbook can hold functions nothing here can calculate. An edit must not leave all of
them without a result when it changed cells that most of them have nothing to do with.
"""

from __future__ import annotations

import io
import re
import warnings
import zipfile
from collections.abc import Iterator
from typing import Any

from alysis_code.office import calculation, sheets
from alysis_code.office.formula_results import LAST_COLUMN, LAST_ROW, area_of, sheet_and_cells

Area = tuple[int, int, int, int]  # left, top, right, bottom

# What these give can change although no cell did, or they look at cells they don't name.
_MOVES = {
    *("TODAY", "NOW", "RAND", "RANDBETWEEN", "RANDARRAY"),
    *("OFFSET", "INDIRECT", "CELL", "INFO", "SHEET", "SHEETS"),
}
# Excel gives their last range the size of the first, however few cells it names.
_RESIZE = {"SUMIF", "AVERAGEIF"}
# Excel's own functions that programs store without the mark for newer ones, "_xlfn.".
_UNMARKED = {"AGGREGATE", "IFNA"}
_LAST = (LAST_COLUMN, LAST_ROW)
_NUMBER = re.compile(r"\s*[+-]?(\d+\.?\d*|\.\d+)([Ee][+-]?\d+)?\s*", re.ASCII)
# How many pairs of areas are compared for one workbook.
_MOST_COMPARED = 10_000_000


def kept_results(
    before: bytes, after: bytes, *, saved_here: bool = False
) -> dict[tuple[str, str], tuple[str | None, str]]:
    """The type and text of the saved result of each formula that rests on no changed cell, by
    sheet and cell. Empty when the workbook had none to go by. `saved_here` says that this
    engine saved it, which stores only results that hold."""
    with zipfile.ZipFile(io.BytesIO(before)) as archive:
        workbook = calculation._xml(archive.read("xl/workbook.xml"))
        settings = workbook.find("{*}calcPr")
        if not saved_here and sheets.wants_calculation(workbook):
            return {}  # A program that can't calculate writes a placeholder.
        if not saved_here and settings is not None and settings.get("calcMode") == "manual":
            return {}  # They can be older than the cells.
        trees = calculation._worksheets(archive)
    saved = {
        (name, cell.get("r")): (cell.get("t"), result.text or "")
        for name, (_, tree) in trees.items()
        for cell in tree.iter(f"{{{calculation.NS}}}c")
        if cell.find(f"{{{calculation.NS}}}f") is not None
        and cell.get("t") != "s"  # A place in a list of texts that an edit writes anew.
        and (result := cell.find(f"{{{calculation.NS}}}v")) is not None
        and (result.text or cell.get("t") == "str")
        # Versions up to 0.18.15 could save a time in a form that is no number.
        and (cell.get("t", "n") != "n" or _NUMBER.fullmatch(result.text))
    }
    if not saved:
        return {}
    affected = _affected(_cells(before), _cells(after))
    return {} if affected is None else {k: v for k, v in saved.items() if k not in affected}


def _cells(data: bytes) -> dict[str, dict[tuple[int, int], Any]]:
    """What each cell holds, with formulas as ``("f", text, area it may fill)``."""
    from openpyxl import load_workbook
    from openpyxl.utils.cell import range_boundaries

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        book = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)

    def held(cell) -> Any:
        value = cell.value
        if cell.data_type != "f":
            return type(value) is bool, value
        if isinstance(value, str):
            return "f", value, (cell.column, cell.row, cell.column, cell.row)
        # It may fill more cells than it did. A data table has no text to go by.
        return "f", getattr(value, "text", None), (*range_boundaries(value.ref)[:2], *_LAST)

    found = {}
    for sheet in book.worksheets:
        sheet.reset_dimensions()
        found[sheet.title] = {
            (cell.row, cell.column): held(cell)
            for row in sheet.iter_rows()
            for cell in row
            if cell.value is not None
        }
    return found


def _affected(before: dict, after: dict) -> set[tuple[str, str]] | None:
    """The formulas whose result may be another one now, or None when that takes too long."""
    from openpyxl.utils.cell import get_column_letter

    names = {name.casefold(): name for name in after}
    waiting: list[tuple[str, Area]] = []
    users: dict[str, dict[Area, list]] = {name: {} for name in names}
    affected = set()

    def touch(name: str, row: int, column: int, formula: tuple) -> None:
        cell = (name, f"{get_column_letter(column)}{row}")
        if cell not in affected:
            affected.add(cell)
            waiting.append((name.casefold(), formula[2]))

    for name, cells in after.items():
        old = before.get(name, {})
        for row, column in cells.keys() | old.keys():
            if (row, column) not in cells or cells[row, column] != old.get((row, column)):
                waiting.append((name.casefold(), (column, row, column, row)))
                if cells.get((row, column), ("",))[0] != "f":
                    affected.add((name, f"{get_column_letter(column)}{row}"))  # None any more.
        for (row, column), value in cells.items():
            if value[0] != "f":
                continue
            areas = _areas(value[1], name.casefold())
            if value != old.get((row, column)) or areas is None:
                touch(name, row, column, value)
                continue
            for sheet, area in areas:
                if sheet not in users:
                    touch(name, row, column, value)  # Another workbook, or several sheets.
                    break
                users[sheet].setdefault(area, []).append((name, row, column, value))
    compared = 0
    while waiting:
        sheet, (left, top, right, bottom) = waiting.pop()
        compared += len(users[sheet])
        if compared > _MOST_COMPARED:
            return None
        hit = [
            area
            for area in users[sheet]
            if area[0] <= right and left <= area[2] and area[1] <= bottom and top <= area[3]
        ]
        for area in hit:
            for formula in users[sheet].pop(area):
                touch(*formula)
    return affected


def _areas(text: str | None, sheet: str) -> list[tuple[str, Area]] | None:
    """The areas a formula uses, each with its case-folded sheet, or None when that is unsure."""
    from openpyxl.formula import Tokenizer
    from openpyxl.utils import FORMULAE

    def used(functions: set[str]) -> Iterator[tuple[str, Area]]:
        for token in Tokenizer(text).items:
            if token.type == "FUNC" and token.subtype == "OPEN":
                function = token.value[:-1].upper()
                name = function.removeprefix("_XLFN.")
                # A function of the workbook's own can look at any cell, and so does a range that
                # ends where a function says: the tokenizer gives A1:INDEX( as one name.
                if name in _MOVES or (
                    name == function and name not in FORMULAE and name not in _UNMARKED
                ):
                    raise ValueError
                functions.add(name)
            elif (token.type, token.subtype) == ("OPERAND", "RANGE"):
                # A name or a table is refused here: where it leads isn't looked up.
                other, reference = sheet_and_cells(token.value, sheet)
                left, top, right, bottom = area_of(reference)
                yield other, (left or 1, top or 1, right or _LAST[0], bottom or _LAST[1])

    if text is None:
        return None
    functions: set[str] = set()
    try:
        areas = list(used(functions))
    except (ValueError, TypeError):
        return None
    if not functions & _RESIZE:
        return areas
    wide = max((right - left for _, (left, _, right, _) in areas), default=0)
    high = max((bottom - top for _, (_, top, _, bottom) in areas), default=0)
    return [
        (other, (left, top, min(left + wide, _LAST[0]), min(top + high, _LAST[1])))
        for other, (left, top, _, _) in areas
    ]
