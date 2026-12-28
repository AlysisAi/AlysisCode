"""Exact sums and counts of an attached list's rows, by the values of a column."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from itertools import compress
from typing import Any

from ..owls_artifacts import OutputError
from .csv_table import CsvTable
from .owl_tables import amounts, dates, hours, is_date, no_amount
from .workbook_lists import SUM_NOT_CALCULATED

MAX_GROUPS = 400
LARGEST_GROUPS = 100
SMALL_TABLE = 20
ALL_ROWS = "all"
_PERIODS = {"month": ("Month", 7), "year": ("Year", 4)}


def grouped(tables: dict[str, CsvTable], args: dict[str, Any]) -> dict[str, Any]:
    """The groups of all lists together, with their sums where a column is to be added up."""
    by, day, summed = (args.get(key) for key in ("groupColumn", "dateColumn", "sumColumn"))
    per, only = args.get("per"), args.get("only") or {}
    start, end = _day(args.get("from")), _day(args.get("to"))
    if per is not None and per not in _PERIODS:
        raise OutputError(f"per takes {' or '.join(_PERIODS)}.")
    if not day and (per or start or end):
        raise OutputError("Name the column of the dates as dateColumn.")
    if not isinstance(only, dict):
        raise OutputError("Give only as an object of headings and the wanted value of each.")
    for column in (*filter(None, (by, day, summed)), *only):
        for name, table in tables.items():
            if column not in table.headings:
                where = f" in {name!r}" if len(tables) > 1 else ""
                raise OutputError(
                    f"There is no column {column!r}{where}. The headings are: "
                    f"{', '.join(table.headings)}."
                )

    def cells(column: str) -> list[str]:
        return [
            row[at]
            for table in tables.values()
            for at in [table.headings.index(column)]
            for row in table.rows
        ]

    names, respelled = _one_spelling(cells(by)) if by else ([], [])
    count = sum(len(table.rows) for table in tables.values())
    # How a column writes its dates and amounts is told by all of it, also by rows left out below.
    days = dates(cells(day), day) if per or start or end else [None] * count
    wanted = [
        (start is None or (when is not None and when >= start))
        and (end is None or (when is not None and when <= end))
        for when in days
    ]
    for column, value in only.items():
        held = cells(column)
        values = {
            plain(item).casefold() for item in (value if isinstance(value, list) else [value])
        }
        fits = [plain(cell).casefold() in values for cell in held]
        if not any(fits):
            known = ", ".join(cell for cell, _ in Counter(held).most_common(20))
            raise OutputError(f"No row holds that in {column!r}. It holds: {known[:600]}.")
        wanted = [both and fit for both, fit in zip(wanted, fits, strict=True)]

    parts = [names] if by else []
    if per:
        parts.append([when.isoformat()[: _PERIODS[per][1]] if when else "" for when in days])
    groups: list[tuple[str, ...]] = list(zip(*(parts or [[ALL_ROWS] * count]), strict=True))
    rows = list(compress(groups, wanted))
    counts = Counter(rows)
    result: dict[str, Any] = {
        "rowCount": len(rows),
        **({"rows_left_out": len(groups) - len(rows)} if len(rows) < len(groups) else {}),
        "groupCount": len(counts),
        "categoryCount": len({key[0] for key in counts}) if by else 0,
        "monthCount": len({key[-1] for key in counts}) if per == "month" else 0,
    }
    if respelled:
        result["capitals_ignored"] = f"Counted together: {'; '.join(respelled[:10])}."
    if by and (unnamed := sum(not key[0] for key in rows)):
        result["without_a_name"] = (
            f"{unnamed} rows hold nothing in {by!r}. Where a list writes a name only once, in the "
            "first of its rows, these belong to the name above them: read the rows first."
        )
    sums: dict[tuple[str, ...], Decimal] = {}
    if summed:
        sums, about = _sums(tables, cells(summed), summed, groups, wanted)
        result.update(about)
    size = sums or counts
    by_size = len(size) > MAX_GROUPS or (
        by and len(size) > SMALL_TABLE and not per and not all(map(is_date, cells(by)))
    )
    order = sorted(size)
    if by_size:
        order.sort(key=lambda key: -abs(size[key]))
        # So that no model adds up the top ten in its head.
        result["largest_first"] = {
            f"total of the first {top}": float(sum(size[key] for key in order[:top]))
            for top in (3, 5, 10, 20, 50)
            if top < len(size)
        }
    if len(order) > MAX_GROUPS:
        order = order[:LARGEST_GROUPS]
        result["only_the_largest_shown"] = (
            f"The {len(order)} largest groups, plus or minus. The counts and total above have all."
        )
    result["columns"] = [
        *([by] if by else []),
        *([_PERIODS[per][0]] if per else []),
        *([] if by or per else ["rows"]),
        *([summed] if summed else []),
        "row count",
    ]
    result["rows"] = [[*key, *([float(sums[key])] if summed else []), counts[key]] for key in order]
    return result


def _one_spelling(cells: list[str]) -> tuple[list[str], list[str]]:
    """The names with one spelling each, as Excel's own groups have it, and which had several."""
    written = Counter(map(plain, cells))
    spellings: dict[str, list[str]] = defaultdict(list)
    for name, _ in written.most_common():
        spellings[name.casefold()].append(name)
    return (
        [spellings[plain(cell).casefold()][0] for cell in cells],
        [", ".join(names) for names in spellings.values() if len(names) > 1],
    )


def plain(value: Any) -> str:
    return " ".join(str(value).split())


def _day(value: Any) -> date | None:
    try:
        return None if value is None else date.fromisoformat(value)
    except (TypeError, ValueError):
        raise OutputError("Give from and to as YYYY-MM-DD.") from None


def _sums(
    tables: dict[str, CsvTable],
    cells: list[str],
    column: str,
    groups: list[tuple[str, ...]],
    wanted: list[bool],
) -> tuple[dict[tuple[str, ...], Decimal], dict[str, Any]]:
    """Each group's sum, and what must be known about them."""
    about: dict[str, Any] = {}
    if sums_without_result := sum(SUM_NOT_CALCULATED == cell for cell in cells):
        cells = ["" if cell == SUM_NOT_CALCULATED else cell for cell in cells]
        about["sums_without_result"] = (
            f"{sums_without_result} cells only add up others of this column. Their formulas have no "
            "result yet, and nothing is counted for them."
        )
    numbers = hours(cells)
    if numbers is None:
        numbers = amounts(cells, column)
    else:
        about["unit"] = "hours: 7.5 is 7:30"
    sums: dict[tuple[str, ...], Decimal] = defaultdict(Decimal)
    for key, amount in compress(zip(groups, numbers, strict=True), wanted):
        if abs(amount) >= Decimal("1e15"):
            raise OutputError(f"A number in column {column!r} is too large to add up.")
        sums[key] += amount
    total = sum(sums.values())
    about["total"] = float(total)
    if empty := sum(map(no_amount, compress(cells, wanted))):
        about["emptyAmounts"] = empty
    total_rows, end = [], 0
    for table in tables.values():
        above = numbers[end : end + len(table.rows) - 1]
        end += len(table.rows)
        if sum(map(bool, above)) > 2 and wanted[end - 1] and numbers[end - 1] == sum(above):
            total_rows.append(end - 1)
    if total_rows:
        about["counted_twice"] = (
            "The last row is the sum of the rows above it and is counted too, under "
            f"{[*dict.fromkeys(groups[at][0] for at in total_rows)]}. Without it the total is "
            f"{total - sum(numbers[at] for at in total_rows)}."
        )
    return sums, about
