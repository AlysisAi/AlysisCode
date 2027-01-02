"""Signs in an edited workbook that a change went to the wrong cells.

An edit is carried out exactly as asked, so a column counted wrongly gives a file that is sound but
wrong. These signs are certain facts about the saved cells; whether they matter is for the reader.
"""

from __future__ import annotations

import io
import re
import warnings
import zipfile
from collections.abc import Iterable, Iterator
from xml.etree import ElementTree

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.styles.numbers import is_date_format
from openpyxl.utils.cell import (
    column_index_from_string,
    coordinate_to_tuple,
    get_column_letter,
    range_boundaries,
)

from . import cell_ranges, charts, list_growth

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


# A sheet's name is looked for only where a word or its quotes begin. From every letter of a long
# word, the time would grow with the square of its length.
_RANGE = re.compile(
    r"(?:(?:(?<!')'((?:[^']|'')+)'|(?<![\w.])([^\W\d][\w.]*))!)?"
    r"\$?([A-Z]{1,3})\$?([0-9]+):\$?([A-Z]{1,3})\$?([0-9]+)(?![\w(])"
)


def _ranges(formula: str, sheet: str) -> Iterator[tuple[str, tuple[int, int, int, int]]]:
    """The areas of several rows that a formula takes, as their sheet and their bounds."""
    for quoted, name, left, top, right, bottom in _RANGE.findall(re.sub(r'"[^"]*"', "", formula)):
        if int(top) < int(bottom):
            place = quoted.replace("''", "'") or name or sheet
            columns = column_index_from_string(left), column_index_from_string(right)
            yield place.casefold(), (columns[0], int(top), columns[1], int(bottom))


def _new_rows(sheet, added: set[tuple[int, int]]) -> dict[int, set[int]]:
    """The rows written directly below rows that were there, each with the columns that go on.
    A row of totals over the rows above it is not one more of them."""
    found: dict[int, set[int]] = {}
    totals = set()
    for row, column in added:
        value = sheet._cells[row, column].value
        above = sheet._cells.get((row - 1, column))
        if isinstance(value, str) and value.startswith("="):
            own = sheet.title.casefold()
            if any(
                place == own and area[3] == row - 1 for place, area in _ranges(value, sheet.title)
            ):
                totals.add(row)
        if (row - 1, column) not in added and above is not None and above.value is not None:
            found.setdefault(row, set()).add(column)
    return {row: columns for row, columns in found.items() if row not in totals}


def _without_formula(sheet, row: int, columns: set[int], added: set[tuple[int, int]]) -> list[str]:
    """The columns beside the new cells that hold a formula in every row but the new ones."""

    def value(at: int, column: int):
        cell = sheet._cells.get((at, column))
        return None if cell is None else cell.value

    beside = set(columns)
    for step in (-1, 1):
        column = min(columns) if step < 0 else max(columns)
        while column + step > 0 and value(row - 1, column + step) is not None:
            column += step
            beside.add(column)
    last = row
    while any((last + 1, column) in added for column in beside):
        last += 1
    result = []
    for column in sorted(beside):
        letter = get_column_letter(column)
        formula, before = value(row - 1, column), value(row - 2, column)
        if (
            isinstance(formula, str)
            and isinstance(before, str)
            and formula.startswith("=")
            and before.startswith("=")
            and cell_ranges._moved(before, f"{letter}{row - 2}", f"{letter}{row - 1}") == formula
            and any(value(at, column) is None for at in range(row, last + 1))
        ):
            result.append(f"{sheet.title}!{letter}{row - 1} {formula[:80]}")
    return result


def _pivot_sources(data: bytes) -> list[str]:
    """The ranges that pivot tables take their data from."""
    found = []
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            if re.fullmatch(r"xl/pivotCache/pivotCacheDefinition\d+\.xml", name):
                for _, item in ElementTree.iterparse(archive.open(name), events=("start",)):
                    if item.tag.endswith("}worksheetSource"):
                        if item.get("ref") and item.get("sheet"):
                            quoted = item.get("sheet").replace("'", "''")
                            found.append(f"'{quoted}'!{item.get('ref')}")
                        break
    return found


def _left_behind(
    book,
    data: bytes,
    added: Iterable[tuple[str, int, int]],
    left_out: Iterable[tuple[str, int, int]],
) -> list[str]:
    """What still ends at the row above new ones: a spreadsheet program extends some of it as the
    row is typed, and an edit nothing."""
    by_sheet: dict[str, set[tuple[int, int]]] = {}
    for name, row, column in added:
        by_sheet.setdefault(name, set()).add((row, column))
    rows, unfilled = {}, []
    for name, cells in by_sheet.items():
        sheet = book[name]
        # Emptying cells that were empty already adds no row.
        cells = {
            place
            for place in cells
            if (cell := sheet._cells.get(place)) is not None and cell.value is not None
        }
        rows[name.casefold()] = found = _new_rows(sheet, cells)
        for row, columns in found.items():
            unfilled += _without_formula(sheet, row, columns, cells)
    for name, row, column in left_out:
        rows.setdefault(name.casefold(), {}).setdefault(row, set()).add(column)
    # Where the new rows begin that a name, a chart or a rule leaves out.
    begin: set[tuple[int, str]] = set()
    titles = {sheet.title.casefold(): sheet.title for sheet in book.worksheets}

    def ends_above(formula: str, sheet: str = "", row: int = 0) -> bool:
        found = {
            (area[3] + 1, titles[place])
            for place, area in _ranges(formula, sheet)
            if any(
                area[0] <= column <= area[2] for column in rows.get(place, {}).get(area[3] + 1, ())
            )
            # A running total ends at its own row.
            and (place, area[3]) != (sheet.casefold(), row)
        }
        if not row:
            begin.update(found)
        return bool(found)

    def is_only_row_above(formula: str, sheet: str = "") -> bool:
        """Whether it takes cells of the one row a list had. Below more rows, one cell is no list."""
        places = list(list_growth._PLACE.finditer(formula))
        if ",".join(place.group() for place in places) != formula.removeprefix("="):
            return False  # More than ranges.
        for place in places:
            left, top, right, bottom = range_boundaries(place["area"])
            named = (place["quoted"] or "").replace("''", "'") or place["plain"] or sheet
            new = rows.get(named.casefold(), {}).get(top + 1, ())
            if top != bottom or top == 1 or not any(left <= column <= right for column in new):
                continue
            cells = next(
                s for s in book.worksheets if s.title.casefold() == named.casefold()
            )._cells
            header, above = (
                [
                    at
                    for (at_row, at), cell in cells.items()
                    if at_row == row and cell.value is not None
                ]
                for row in (top - 1, top - 2)
            )
            # A single text above the header is the list's title.
            if any(left <= column <= right for column in header) and len(above) < 2:
                begin.add((top + 1, titles[named.casefold()]))
                return True
        return False

    result = []
    if unfilled:
        result.append(
            "The rows above a new row have a formula in a column where the new row has nothing: "
            f"{'; '.join(unfilled[:_MAX_EXAMPLES])}. Fill it down if the new row is one more of them."
        )
    if not any(rows.values()):
        return result
    formulas = [
        f"{sheet.title}!{cell.coordinate} {text[:80]}"
        for sheet in book.worksheets
        for cell in sheet._cells.values()
        if cell.data_type == "f"
        # An array formula, as a total with FILTER is saved, has its text inside.
        and isinstance(text := getattr(cell.value, "text", cell.value), str)
        and ends_above(text, sheet.title, cell.row)
    ]
    others = [
        f"the name {item.name}"
        for names in (book.defined_names, *(sheet.defined_names for sheet in book.worksheets))
        for item in names.values()
        if not item.name.startswith("_xlnm.")
        and (ends_above(item.value or "") or is_only_row_above(item.value or ""))
    ]
    for sheet in book.worksheets:
        filtered = sheet.auto_filter.ref
        if filtered and ends_above(filtered, sheet.title):
            others.append(f"the filter of {sheet.title}!{filtered}")
        if sheet.print_area and ends_above(sheet.print_area, sheet.title):
            others.append(f"the print area of {sheet.title}")
        others += [
            f"the conditional format of {sheet.title}!{rule.sqref}"[:120]
            for rule in sheet.conditional_formatting
            if ends_above(str(rule.sqref), sheet.title)
        ]
        others += [
            f"the rule for what may be entered in {sheet.title}!{rule.sqref}"[:120]
            for rule in sheet.data_validations.dataValidation
            if ends_above(str(rule.sqref), sheet.title)
        ]
    others += [
        f"the pivot table's data {source}" for source in _pivot_sources(data) if ends_above(source)
    ]
    others += [
        f"the drop-down list of {sheet.title}!{rule.sqref}"[:120]
        for sheet in book.worksheets
        for rule in sheet.data_validations.dataValidation
        if rule.type == "list" and ends_above(rule.formula1 or "", sheet.title)
    ]
    others += [
        f"the chart {chart.get('title') or 'at ' + chart.get('anchor', '?')} on {sheet}"
        for sheet, listed in charts.xlsx_charts(data).items()
        for chart in listed
        if any(
            ends_above(values) or is_only_row_above(values)
            for series in chart["series"]
            if (values := series.get("values_range") or "")
        )
    ]
    if formulas:
        result.append(
            f"Formulas whose range ends at the row above the new rows leave them out: "
            f"{'; '.join(formulas[:_MAX_EXAMPLES])}"
            + (
                f" and {len(formulas) - _MAX_EXAMPLES} more"
                if len(formulas) > _MAX_EXAMPLES
                else ""
            )
            + ". Change those that are meant to cover the whole list in one more edit of this output. "
            "A subtotal of earlier rows, such as the last quarter's, is right as it is."
        )
    if others:
        where = ", ".join(f"from row {row} on {title}" for row, title in sorted(begin))
        result.append(
            f"The new rows ({where}) are also not part of {'; '.join(others[:_MAX_EXAMPLES])}, "
            "which ends at the row above them. An edit can't change that. If they belong there, "
            "tell the person."
        )
    return result


def findings(
    data: bytes,
    written: Iterable[tuple[str, str]],
    added_cells: Iterable[tuple[str, int, int]] = (),
    left_out_cells: Iterable[tuple[str, int, int]] = (),
) -> list[str]:
    """What stands out about the (sheet, cell) pairs that an edit wrote. `added_cells` are those
    of them that were empty, as (sheet, row, column), and `left_out_cells` those directly below a
    list that may belong to it though its ranges end above them."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # features this reading does not need
        book = load_workbook(io.BytesIO(data), keep_links=False)
    try:
        sheets = {sheet.title.casefold(): sheet for sheet in book.worksheets}
        on_text: list[tuple[str, str, str]] = []
        undated: list[str] = []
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
            if sheet.cell(row, column).data_type != "f" or not isinstance(value, str):
                if (
                    isinstance(value, str)
                    and is_date_format(sheet.cell(row, column).number_format)
                    and any(character.isnumeric() for character in value)
                ):
                    undated.append(f"{name}!{reference} {value[:40]!r}")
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
        if undated:
            result.append(
                f"{len(undated)} of the cells written here have a date or time format but hold text, "
                "which sorting and formulas don't take as a date. For a real one, give ISO text such "
                "as 2026-03-31 or 08:15 and set number_format in the same change; more than 24 hours "
                f"is a number of days. {'; '.join(undated[:_MAX_EXAMPLES])}."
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
        return result + _left_behind(book, data, added_cells, left_out_cells)
    finally:
        book.close()
