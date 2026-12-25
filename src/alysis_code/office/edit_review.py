"""Signs in an edited workbook that a change went to the wrong cells.

An edit is carried out exactly as asked, so a column counted wrongly gives a file that is sound but
wrong. These signs are certain facts about the saved cells; whether they matter is for the reader.
"""

from __future__ import annotations

import io
import warnings
from collections.abc import Iterable

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.utils.cell import coordinate_to_tuple, get_column_letter

_ARITHMETIC = {"+", "-", "*", "/", "^"}
_MAX_EXAMPLES = 5


def _calculated_with(formula: str) -> list[str]:
    """The single cells the formula adds, subtracts, multiplies, divides or raises directly."""
    try:
        items = [item for item in Tokenizer(formula).items if item.type != "WHITE-SPACE"]
    except TokenizerError:
        return []

    def arithmetic(index: int) -> bool:
        return (
            0 <= index < len(items)
            and items[index].type == "OPERATOR-INFIX"
            and items[index].value in _ARITHMETIC
        )

    return [
        item.value
        for index, item in enumerate(items)
        if item.type == "OPERAND"
        and item.subtype == "RANGE"
        and ":" not in item.value
        and (arithmetic(index - 1) or arithmetic(index + 1))
    ]


def _never_a_number(value) -> bool:
    # Text such as "12" or "3 May" can still count as a number, in ways that depend on the
    # language of the program. Text without any digit never does, in any script.
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not value.startswith("=")
        and not any(character.isnumeric() for character in value)
    )


def _without_error(data: bytes, cells: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Those of the cells whose saved result is known and no error."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        book = load_workbook(io.BytesIO(data), data_only=True, keep_links=False)
    try:
        sheets = {sheet.title.casefold(): sheet for sheet in book.worksheets}
        results = {place: sheets[place[0].casefold()][place[1]] for place in cells}
        return {
            place
            for place, cell in results.items()
            if cell.data_type != "e" and (cell.value is not None or cell.data_type in ("s", "str"))
        }
    finally:
        book.close()


def findings(data: bytes, written: Iterable[tuple[str, str]]) -> list[str]:
    """What stands out about the (sheet, cell) pairs that an edit wrote."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # features this reading does not need
        book = load_workbook(io.BytesIO(data), keep_links=False)
    try:
        sheets = {sheet.title.casefold(): sheet for sheet in book.worksheets}
        on_text: list[tuple[str, str, str]] = []
        columns: dict[str, set[int]] = {}
        cells = set(written)
        for name, reference in sorted(
            cells, key=lambda item: (item[0], coordinate_to_tuple(item[1]))
        ):
            sheet = sheets[name.casefold()]
            row, column = coordinate_to_tuple(reference)
            value = sheet.cell(row, column).value
            if value is None:
                continue
            columns.setdefault(name, set()).add(column)
            if not isinstance(value, str) or not value.startswith("="):
                continue
            for operand in _calculated_with(value):
                other, _, target = operand.rpartition("!")
                if other.startswith("'") and other.endswith("'"):
                    other = other[1:-1].replace("''", "'")
                try:
                    place = coordinate_to_tuple(target.replace("$", ""))
                except ValueError:
                    continue  # a name
                source = sheets.get(other.casefold()) if other else sheet
                found = source._cells.get(place) if source is not None else None
                if found is not None and _never_a_number(found.value):
                    said = (
                        f"{name}!{reference} {value[:80]}: {operand} holds the text "
                        f"{found.value[:40]!r}"
                    )
                    on_text.append((name, reference, said))
                    break
        result = []
        if on_text:
            # A formula can take text into account, as IFERROR does: then it has a proper result.
            fine = _without_error(data, {(name, reference) for name, reference, _ in on_text})
            on_text = [item for item in on_text if item[:2] not in fine]
        if on_text:
            result.append(
                f"{len(on_text)} of the formulas written here calculate with a cell that holds text, so "
                "they show an error instead of a number. Check their columns and rows against the "
                "sheet. " + "; ".join(said for _, _, said in on_text[:_MAX_EXAMPLES]) + "."
            )
        for name, added in columns.items():
            sheet = sheets[name.casefold()]
            held = {
                column
                for (row, column), cell in sheet._cells.items()
                if cell.value is not None and (name, cell.coordinate) not in cells
            }
            # Only a new column beside the data: one inside it has its place already.
            if held and min(added) > max(held) + 1:
                gap = range(max(held) + 1, min(added))
                names = ", ".join(get_column_letter(column) for column in gap[:_MAX_EXAMPLES])
                result.append(
                    f"On {name}, the data ended at column {get_column_letter(max(held))}, and the "
                    f"new cells begin at column {get_column_letter(min(added))}. Left empty between "
                    f"them: {names}. If the new column belongs directly beside the data, it is "
                    "in the wrong place."
                )
        return result
    finally:
        book.close()
