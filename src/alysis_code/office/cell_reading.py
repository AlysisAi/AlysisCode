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
from datetime import date, datetime, time, timedelta
from pathlib import Path

from ..unicode_text import name_meant
from .strict import declares_entities, has_formulas

MAX_PART_JSON = 24_000
MAX_CELL_TEXT = 512
MAX_AREAS = 50
MAX_FOUND_CELLS = 100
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
def _open(data: bytes, *, saved_results: bool, rich_text: bool = False):
    from openpyxl import load_workbook

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # features this reading does not need
        book = load_workbook(
            io.BytesIO(data),
            read_only=True,
            data_only=saved_results,
            keep_links=False,
            rich_text=rich_text,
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
        found = name_meant(named, names)
        if found is None:
            raise ValueError(
                "cells must name one of the workbook's sheets, for example "
                f'"{names[0]}!A1:D200". Its sheets: {", ".join(names)}.'
            )
        named = found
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


def _targets(book, cells: str) -> list[tuple[str, tuple[int, int, int | None, int | None]]]:
    """Every area that ``cells`` names, separated by commas or semicolons. One without a sheet is
    on the sheet of the area before it, as in a formula."""
    pieces = re.split(r"([,;])", cells)
    targets: list = []
    at = 0
    while at < len(pieces) and not (targets and not "".join(pieces[at:]).strip(" ,;")):
        # A sheet's name can hold a comma too, so the longest piece that names an area counts.
        for end in range(len(pieces), at, -2):
            area = "".join(pieces[at:end]).strip()
            if targets and _RANGE.fullmatch(area) and area not in book.sheetnames:
                quoted = targets[-1][0].replace("'", "''")
                area = f"'{quoted}'!{area}"
            try:
                targets.append(_target(book, area))
                break
            except ValueError:
                if end == at + 1:
                    raise
        at = end + 1
        if len(targets) > MAX_AREAS:
            raise ValueError(f"cells takes at most {MAX_AREAS} areas in one call.")
    return targets


@contextmanager
def _reading(data: bytes):
    """The workbook with its saved results, and with its formulas."""
    with _open(data, saved_results=True) as saved:
        if has_formulas(data):
            with _open(data, saved_results=False) as written:
                yield saved, written
        else:
            # What is written is what is saved: once through a long sheet is enough.
            yield saved, None


def _rows(saved, written, name: str, area) -> Iterator:
    """The row numbers, values and formulas of an area."""
    top, left, bottom, right = area
    bounds = {"min_row": top, "min_col": left, "max_row": bottom, "max_col": right}
    if written is None:
        for number, row in enumerate(saved[name].iter_rows(**bounds), top):
            values = [_saved(cell) for cell in row]
            yield number, values, values
        return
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


def _named(name: str, area: tuple[int, int, int | None, int | None]) -> str:
    from openpyxl.utils import get_column_letter

    top, left, bottom, right = area
    return (
        f"{name}!{get_column_letter(left)}{top}:"
        f"{get_column_letter(right or _LAST_COLUMN)}{bottom or _LAST_ROW}"
    )


def read_part(data: bytes, cells: str, *, check: Callable[[], None] = lambda: None) -> dict:
    """The rows of ``cells`` that fit one answer, and the areas that are left."""
    from openpyxl.utils import get_column_letter

    parts: list[dict] = []
    left_over: list[str] = []
    size = 0
    with _reading(data) as books:
        targets = _targets(books[0], cells)
        for name, area in targets:
            if left_over:
                left_over.append(_named(name, area))
                continue
            _top, left, bottom, right = area
            rows: list[dict] = []
            parts.append({"sheet": name, "rows": rows})
            for number, values, formulas in _rows(*books, name, area):
                check()
                # Each value carries its column. Counted along a list, a column is easily one off.
                shown = {
                    get_column_letter(column): value
                    for column, (saved, written) in enumerate(
                        zip(values, formulas, strict=False), left
                    )
                    if (value := _shown(saved, written)) is not None
                }
                if not shown:
                    continue
                added = len(json.dumps(shown, ensure_ascii=False)) + 10
                if size + added > MAX_PART_JSON:
                    if not size:
                        raise ValueError(
                            f"Row {number} is too wide for one read. Ask for fewer columns, for "
                            f'example "{name}!{get_column_letter(left)}{number}:'
                            f'{get_column_letter(min(left + 19, _LAST_COLUMN))}{number}".'
                        )
                    left_over.append(_named(name, (number, left, bottom, right)))
                    break
                rows.append({"row": number, **shown})
                size += added
    result = {**parts[0], "note": NOTE} if len(targets) == 1 else {"areas": parts, "note": NOTE}
    if left_over:
        result["next_cells"] = ";".join(left_over)
    return result


def find_cells(
    data: bytes, wanted: str, cells: str | None, *, check: Callable[[], None] = lambda: None
) -> dict:
    """The cells whose value or formula holds ``wanted``, in the whole workbook or in ``cells``."""
    from openpyxl.utils import get_column_letter

    from ..documents.finding import _LEVELS, NOTHING_FOUND, _looker

    look = _looker(wanted)
    found: list[list[dict]] = [[] for _ in _LEVELS]  # closest first
    counts = [0] * len(_LEVELS)
    missing = 0
    with _reading(data) as books:
        targets = (
            _targets(books[0], cells)
            if cells is not None
            else [(sheet.title, (1, 1, None, None)) for sheet in books[0].worksheets]
        )
        for name, area in targets:
            for number, values, formulas in _rows(*books, name, area):
                check()
                for column, (saved, written) in enumerate(
                    zip(values, formulas, strict=False), area[1]
                ):
                    formula = _is_formula(written, saved)
                    if saved is None and not formula:
                        continue
                    missing += saved is None
                    texts = [str(_csv_value(saved))]
                    if formula:
                        texts.append(str(getattr(written, "text", written) or ""))
                    match = min(filter(None, map(look, texts)), default=None)
                    if match is None:
                        continue
                    counts[match[0]] += 1
                    if len(found[match[0]]) < MAX_FOUND_CELLS:
                        place = f"{name}!{get_column_letter(column)}{number}"
                        found[match[0]].append({"cell": place, "value": _shown(saved, written)})
    closest = next((level for level, count in enumerate(counts) if count), None)
    if closest is None:
        note = f"{NOTHING_FOUND} Numbers are looked for as they are stored, such as 1234.5."
        result = {"matched": "nothing", "found": [], "note": note}
    else:
        shown, size = [], 0
        for cell in found[closest]:
            size += len(json.dumps(cell, ensure_ascii=False))
            if shown and size > MAX_PART_JSON:
                break
            shown.append(cell)
        result = {"matched": _LEVELS[closest], "found": shown}
        if more := counts[closest] - len(shown):
            result["more_cells_with_matches"] = more
        if looser := sum(counts[closest + 1 :]):
            result["less_exact_matches"] = looser
    if missing:
        # An error such as #REF! shows only once a formula was calculated.
        result["formulas_without_a_saved_result"] = missing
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
                    "Name a smaller range. To total or compare more rows than that, inspect the "
                    "workbook with cells and a new .csv file as output, and calculate from that file."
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


def _csv_value(value: object) -> object:
    """A cell's value the way a spreadsheet or a script reads it back from a CSV file."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).upper()
    if isinstance(value, datetime):
        value = value.replace(tzinfo=None)
        return value.date().isoformat() if value.time() == time() else value.isoformat(" ")
    if isinstance(value, timedelta):
        minutes, seconds = divmod(round(abs(value).total_seconds()), 60)
        sign = "-" if value < timedelta() else ""
        return f"{sign}{minutes // 60:02}:{minutes % 60:02}:{seconds:02}"
    return value


def save_csv(
    data: bytes,
    cells: str,
    output: Path,
    *,
    allow: Callable[[], object] = lambda: None,
    check: Callable[[], None] = lambda: None,
) -> dict:
    """Write every row of ``cells`` to a new UTF-8 CSV file, once ``allow`` has let it."""
    with _reading(data) as books:
        targets = _targets(books[0], cells)
        if len(targets) > 1:
            raise ValueError("A CSV file takes one area. Use one call and one file for each.")
        [(name, area)] = targets
        allow()
        return _written_csv(_rows(*books, name, area), name, output, check)


def _written_csv(found: Iterator, name: str, output: Path, check: Callable[[], None]) -> dict:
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
                writer.writerow(
                    value.plain if isinstance(value, _Code) else _csv_value(value)
                    for value in values
                )
    except BaseException:
        if created:
            output.unlink(missing_ok=True)
        raise
    return {
        "sheet": name,
        "csv_rows": written_rows,
        **({"formulas_without_a_saved_result": missing} if missing else {}),
        "note": "UTF-8, comma-separated, dates as YYYY-MM-DD, times and durations as hh:mm:ss, "
        "postcodes and other codes with the zeros and dashes they are shown with. Formulas are "
        "given as their saved results.",
    }


def overview(data: bytes, reason: str, *, check: Callable[[], None] = lambda: None) -> dict:
    """What a workbook beyond the editing limits holds: its sheets, their sizes and first cells."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        # The check that found the size stopped there, before it had seen every part.
        for part in archive.infolist():
            if part.filename.endswith((".xml", ".rels")) and declares_entities(archive, part):
                raise ValueError("Workbook XML must not contain DTDs or entities")
    sheets = []
    with _open(data, saved_results=False) as book:
        for sheet in book.worksheets:
            last_row = last_column = count = 0
            for number, values in enumerate(sheet.iter_rows(values_only=True), 1):
                check()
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
        **(
            {"first_cells": read_part(data, f"{first}!1:{_LAST_ROW}", check=check)} if first else {}
        ),
    }


def every_place(
    data: bytes, changes: list, *, check: Callable[[], None] = lambda: None
) -> tuple[list, list[dict]]:
    """``changes`` with each {find, replace} as the cells it changes, and what each of them met."""
    from openpyxl.cell.rich_text import CellRichText

    from .everywhere import new_pieces, whole_matches

    wanted = [change for change in changes if isinstance(change, dict) and "find" in change]
    if not wanted:
        return changes, []
    for change in wanted:
        if set(change) - {"find", "replace", "sheet"} or not all(
            isinstance(change.get(key), str) and change[key].strip() for key in ("find", "replace")
        ):
            raise ValueError("A change of every place takes find and replace, and optionally sheet")
    others = [change for change in changes if change not in wanted]
    taken = {(change.get("sheet"), change.get("cell")) for change in others if "cell" in change}
    met = [{"find": change["find"], "cells": 0} for change in wanted]
    formulas: list[list[str]] = [[] for _ in wanted]
    numbers: list[list[str]] = [[] for _ in wanted]
    mixed: list[list[str]] = [[] for _ in wanted]
    inside = [0] * len(wanted)
    cells = []
    with _open(data, saved_results=False, rich_text=True) as book:
        names = [sheet.title for sheet in book.worksheets]
        if unknown := {change["sheet"] for change in wanted if "sheet" in change} - {*names}:
            raise ValueError(
                f"No sheet named {', '.join(sorted(unknown))}. Sheets: {', '.join(names)}"
            )
        for sheet in book.worksheets:
            here = [
                i for i, change in enumerate(wanted) if change.get("sheet") in (None, sheet.title)
            ]
            for row in sheet.iter_rows() if here else ():
                check()
                for cell in row:
                    value = cell.value
                    if value is None or isinstance(value, bool):
                        continue
                    place = f"{sheet.title}!{getattr(cell, 'coordinate', '')}"
                    several_looks = isinstance(value, CellRichText)
                    value = str(value) if several_looks else value
                    if not isinstance(value, str) or cell.data_type == "f":
                        for index in here:
                            if whole_matches(str(value), wanted[index]["find"])[0]:
                                (formulas if isinstance(value, str) else numbers)[index].append(
                                    place
                                )
                        continue
                    [text], counts = new_pieces(
                        [(value, True)], [(wanted[i]["find"], wanted[i]["replace"]) for i in here]
                    )
                    for index, (times, longer) in zip(here, counts, strict=True):
                        met[index]["cells"] += bool(times)
                        inside[index] += longer
                        if times and several_looks:
                            mixed[index].append(place)
                    if text != value and (sheet.title, cell.coordinate) not in taken:
                        cells.append({"sheet": sheet.title, "cell": cell.coordinate, "value": text})
    for index, found in enumerate(met):
        for key, places in (
            ("formulas_left_as_they_are", formulas),
            ("numbers_left_as_they_are", numbers),
            ("cells_now_in_one_look", mixed),
        ):
            if places[index]:
                found[key] = places[index][:20]
        if inside[index]:
            found["left_inside_longer_words"] = inside[index]
        if not found["cells"]:
            left = {key: value for key, value in found.items() if key not in ("find", "cells")}
            raise ValueError(
                f"No text cell has {found['find']!r} as words of its own."
                + (f" {json.dumps(left, ensure_ascii=False)}" if left else "")
            )
    return [*others, *cells], met
