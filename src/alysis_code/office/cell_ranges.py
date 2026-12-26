"""One spreadsheet change for a whole range, spread over its cells the way filling down does."""

from __future__ import annotations

from copy import copy

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter, range_boundaries

GUIDE = (
    "One change can fill a range: {sheet, range: 'E2:E61', formula: '=D2*20%', format_like: 'D2'}. "
    "Write the formula for the range's first cell; its relative references move along with each "
    "cell, as when filling down, and $ keeps one fixed. A value is repeated. format_like also "
    "works with a single cell: it copies the look of an existing cell (font, fill, borders, "
    "number format, column width for a new column) and moves along with the range too. Cells that "
    "don't exist yet, such as a new column or new rows under the data, are added. Rows written "
    "directly below a table join it, as when typing them; see extended_tables in the result. A row "
    "of totals stays outside: give it formulas over the table's rows, not typed sums."
)


def _bounds(value: object, position) -> tuple[int, int, int, int]:
    first, separator, last = value.partition(":") if isinstance(value, str) else ("", "", "")
    top, left = position(first)
    bottom, right = position(last) if separator else (top, left)
    if bottom < top or right < left:
        raise ValueError("A range goes from its top left cell to its bottom right one, as E2:E61")
    return top, left, bottom, right


def _moved(formula: str, origin: str, cell: str) -> str:
    try:
        return Translator(formula, origin=origin).translate_formula(cell)
    except TokenizerError as error:
        raise ValueError("The range's formula cannot be read") from error


def expand(changes: list, position, limit: int) -> list:
    """Each change for a range as one change per cell; the others as they are."""
    result: list = []
    for change in changes:
        if not isinstance(change, dict) or not {"range", "format_like"} & set(change):
            result.append(change)
            continue
        if ("range" in change) == ("cell" in change):
            raise ValueError("A change names either one cell or one range")
        first_row, first_column, last_row, last_column = _bounds(
            change.get("range", change.get("cell")), position
        )
        if len(result) + (last_row - first_row + 1) * (last_column - first_column + 1) > limit:
            raise ValueError(f"The changes cover more than {limit} cells")
        origin = f"{get_column_letter(first_column)}{first_row}"
        like = position(change["format_like"]) if "format_like" in change else None
        rest = {k: v for k, v in change.items() if k not in {"range", "cell", "format_like"}}
        for row in range(first_row, last_row + 1):
            for column in range(first_column, last_column + 1):
                cell = f"{get_column_letter(column)}{row}"
                entry = {**rest, "cell": cell}
                if isinstance(entry.get("formula"), str) and cell != origin:
                    entry["formula"] = _moved(entry["formula"], origin, cell)
                if like:
                    entry["format_like"] = (
                        f"{get_column_letter(like[1] + column - first_column)}"
                        f"{like[0] + row - first_row}"
                    )
                result.append(entry)
    return result


def _uses_like_a_total(formula: str, row: int, sheet: str, bounds) -> bool:
    """Whether a formula in `row` takes values from several of the table's rows, or from all of
    them as a range, and from no cell of its own row. A share of the total or a rank does that."""
    left, top, right, bottom = bounds
    used: set[int] = set()
    whole = False
    try:
        operands = [
            item.value
            for item in Tokenizer(formula).items
            if item.type == "OPERAND" and item.subtype == "RANGE"
        ]
    except TokenizerError:
        return False
    for operand in operands:
        other, separator, area = operand.rpartition("!")
        if other.startswith("'") and other.endswith("'"):
            other = other[1:-1].replace("''", "'")
        if separator and other.casefold() != sheet.casefold():
            continue
        try:
            first_column, first, last_column, last = range_boundaries(area)
        except (ValueError, TypeError):
            continue  # a name
        if (first_column or 1) <= right and (last_column or right) >= left:
            if first is not None and first <= row <= (last or row):
                return False
            first, last = max(first or 1, top + 1), min(last or bottom, bottom)
            used.update((first, last) if first < last else (first,) if first == last else ())
            whole = whole or (":" in area and (first, last) == (top + 1, bottom))
    return whole or len(used) > 1


def _is_total(formula, above, place: tuple[int, int], sheet: str, bounds) -> bool:
    """Whether a cell under a table is a total over it, not one more row of its data.

    A total takes values from several of the table's rows. So does a running total, which is an
    ordinary column: its formula is the one above it, filled down."""
    if not isinstance(formula, str) or not formula.startswith("="):
        return False
    if not _uses_like_a_total(formula, place[0], sheet, bounds):
        return False
    if not isinstance(above, str) or not above.startswith("="):
        return True
    row, letter = place[0], get_column_letter(place[1])
    try:
        return _moved(above, f"{letter}{row - 1}", f"{letter}{row}") != formula
    except ValueError:
        return True


def rows_joining_table(bounds, before, now, written, merged, *, sheet: str) -> tuple[int, bool]:
    """The last row of a table after an edit wrote rows directly below it, and whether a row of
    totals was written below that.

    A spreadsheet program takes such a row into the table as it is typed, so that totals, filters
    and formulas about the table include it. Rows that already held something stay outside, and so
    does a row of totals: inside the table, everything that adds up the table would count twice.
    So does a row with merged cells: a table that has any is damaged for a spreadsheet program.
    `before` and `now` give what a cell held and holds, None for an empty one."""
    left, top, right, bottom = bounds
    columns = range(left, right + 1)
    while (
        any(written(bottom + 1, column) for column in columns)
        and any(now(bottom + 1, column) is not None for column in columns)
        and all(before(bottom + 1, column) is None for column in columns)
        and not any(merged(bottom + 1, column) for column in columns)
    ):
        area = left, top, right, bottom
        if any(
            _is_total(
                now(bottom + 1, column), now(bottom, column), (bottom + 1, column), sheet, area
            )
            for column in columns
        ):
            return bottom, True
        bottom += 1
    return bottom, False


def outside(sheet: str, table: str, row: int) -> dict:
    """The note about a row of totals that stays outside its table."""
    return {
        "sheet": sheet,
        "table": table,
        "row": row,
        "reason": "It adds up the table's rows, so it is not one of them.",
    }


def no_such_look(like: str, last_row: int, last_column: int) -> ValueError:
    """The error for a look to copy from a cell that isn't there, which may be a miscount."""
    return ValueError(
        f"format_like must name an existing cell of the same sheet. {like} is not one: the sheet's "
        f"cells end at column {get_column_letter(max(last_column, 1))} and row {last_row}. Check "
        "the columns and rows of the whole change against the sheet."
    )


def copy_look(cell, like: str, extent: tuple[int, int]) -> None:
    """Give a cell the look of an existing one, and a column without a width that one's.

    `extent` is the last row and column the sheet had before the edit, for the error."""
    sheet = cell.parent
    row, column = coordinate_to_tuple(like)
    if (row, column) not in sheet._cells:
        raise no_such_look(like, *extent)
    source = sheet.cell(row, column)
    if source.has_style:
        cell._style = copy(source._style)
    old, new = get_column_letter(column), get_column_letter(cell.column)
    if new not in sheet.column_dimensions and old in sheet.column_dimensions:
        dimension = sheet.column_dimensions[old]
        if dimension.customWidth and dimension.width:
            sheet.column_dimensions[new].width = dimension.width
