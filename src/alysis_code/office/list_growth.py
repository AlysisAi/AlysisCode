"""What belongs to a list grows with it when an edit writes rows directly below it.

A filter, the rules that colour or check its cells, a name, a chart, the print area: each holds the
range of the list it was made for. A spreadsheet program takes most of them along as a row is
typed. Without that, a new row is left out of them, and nobody sees it.

A range grows only where it is clear that it covers the list from its first row to its last.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable

from lxml import etree
from openpyxl.utils.cell import get_column_letter, range_boundaries

from . import cell_ranges

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
_MAX_SHOWN = 20
#: Left, top, right, bottom.
Bounds = tuple[int, int, int, int]
_AREA = re.compile(r"\$?[A-Z]{1,3}\$?[0-9]+(?::\$?[A-Z]{1,3}\$?[0-9]+)?")
_PLACE = re.compile(
    r"(?:(?:'(?P<quoted>(?:[^']|'')+)'|(?P<plain>[^\s'!,:()]+))!)?"
    r"(?P<area>\$?[A-Z]{1,3}\$?[0-9]+(?::\$?[A-Z]{1,3}\$?[0-9]+)?)"
)
_FIXED = re.compile(r"(?<![\w.!:$'])(\$?[A-Z]{1,3}\$)([0-9]+)(:\$?[A-Z]{1,3}\$)([0-9]+)(?![\w(:])")


class Lists:
    """The lists of one sheet, before and after an edit.

    ``before`` and ``now`` give what a cell held and holds, None for an empty one; ``written`` and
    ``merged`` say whether the edit wrote a cell and whether it is part of a merged one."""

    def __init__(
        self,
        sheet: str,
        before: Callable[[int, int], object],
        now: Callable[[int, int], object],
        written: Callable[[int, int], bool],
        merged: Callable[[int, int], bool],
    ) -> None:
        self.sheet = sheet
        self._before, self._now, self._written, self._merged = before, now, written, merged
        self._ends: dict[tuple, int] = {}
        #: The cells directly below lists that grew: a total or a note, looked at and left out.
        self.below: set[tuple[int, int]] = set()
        #: Those directly below the end a list has now that may be one more row of it.
        self.left_out: set[tuple[int, int]] = set()
        self._summed: dict[tuple, int] = {}
        #: For a column and the row a sum begins at: what it was at each row it was asked for.
        self._sums: dict[tuple, dict[int, tuple[float, int]]] = {}

    def _columns(self, area: Bounds) -> range:
        """The columns of the list that the area is in: those beside it that are filled too."""
        left, top, right, bottom = area

        def filled(column: int) -> bool:
            return any(
                self._before(row, column) is not None for row in {max(top - 1, 1), top, bottom}
            )

        while left > 1 and filled(left - 1):
            left -= 1
        while filled(right + 1):
            right += 1
        return range(left, right + 1)

    def _filled(self, row: int, columns: range, held) -> int:
        return sum(held(row, column) is not None for column in columns)

    def _sum(self, held, column: int, first: int, last: int) -> tuple[float, int]:
        """The sum of a column's numbers from one row to another, and how many there are."""
        key = (held is self._now, column, first)
        known = self._sums.setdefault(key, {first - 1: (0.0, 0)})
        if last not in known:
            # Rows are asked for from the top down, but not each: one without a number needs no sum.
            done = next(reversed(known))
            if done > last:
                done = first - 1
            total, count = known[done]
            numbers = [
                value
                for row in range(done + 1, last + 1)
                if isinstance(value := held(row, column), int | float)
                and not isinstance(value, bool)
            ]
            known[last] = total + math.fsum(numbers), count + len(numbers)
        return known[last]

    def _summed_to(self, held, columns: range, header: int) -> int:
        """The last row that a formula below it takes together with all rows of the list above."""
        key = (held is self._now, columns, header)
        if key not in self._summed:
            end, row = 0, header + 1
            while self._filled(row, columns, held):
                for column in columns:
                    value = held(row, column)
                    if not isinstance(value, str) or not value.startswith("="):
                        continue
                    for place in _PLACE.finditer(value):
                        named = (place["quoted"] or "").replace("''", "'") or place["plain"]
                        left, top, right, bottom = range_boundaries(place["area"])
                        if (
                            (named or self.sheet).casefold() == self.sheet.casefold()
                            and top <= header + 1
                            and bottom < row
                            and left <= columns[-1]
                            and right >= columns[0]
                        ):
                            end = max(end, bottom)
                row += 1
            self._summed[key] = end
        return self._summed[key]

    def _adds_up(self, held, row: int, columns: range, header: int, last: int) -> bool:
        """Whether a row adds up the list that ends at ``last`` by its formulas."""
        area = columns[0], header, columns[-1], last
        return any(
            cell_ranges._is_total(
                held(row, column), held(row - 1, column), (row, column), self.sheet, area
            )
            for column in columns
        )

    def _is_total(self, held, row: int, columns: range, header: int, last: int) -> bool:
        """Whether a row adds up the list that ends at ``last``, by its formulas or its numbers.

        One number can be the sum of those above by chance. By numbers it takes the sum in every
        column of numbers, and no formula below that adds the row up with the others. Where a row
        can still be both, it counts as a total: a row left out is named, but a total among the
        rows would make a chart or a name wrong."""
        if self._adds_up(held, row, columns, header, last):
            return True
        added_up = []
        for column in columns:
            value = held(row, column)
            if isinstance(value, int | float) and not isinstance(value, bool) and value:
                total, count = self._sum(held, column, header + 1, last)
                if count > 1:
                    # Before its sums a total has a word or nothing. A number is one that counts rows.
                    counts = column == columns[0] and len(columns) > 1
                    added_up.append(not counts and math.isclose(total, value, rel_tol=1e-9))
        return bool(added_up) and all(added_up) and row > self._summed_to(held, columns, header)

    def end(self, area: Bounds, *, printed: bool = False) -> int:
        """The last row that an area has now: a later one where the list it covers grew.

        ``printed`` is an area to print. It needs not begin with the list, and a new row of totals
        belongs to it."""
        key = area, printed
        if key not in self._ends:
            self._ends[key] = self._end(area, printed)
        return self._ends[key]

    def _look_below(self, bottom: int, last: int, columns: range, header: int) -> None:
        """Tell what an edit wrote directly below a list that ended at ``bottom`` and now ends at
        ``last``: its total or a note that was there before, or what may be one more row."""
        row = last + 1
        if not self._filled(row, columns, self._now):
            return

        def looks(held, at: int) -> list:
            """Its texts, and where it has a number or a formula."""
            values = [held(at, column) for column in columns]
            return [
                value if value is None or (isinstance(value, str) and value[:1] != "=") else True
                for value in values
            ]

        now = looks(self._now, row)
        if self._adds_up(self._now, row, columns, header, last) or (
            now != looks(self._before, bottom)
            and any(looks(self._before, at) == now for at in range(bottom + 1, row + 1))
        ):
            if last > bottom:
                self.below |= {(row, column) for column in columns}
        # What only changed in its place is no new row, unless new ones follow.
        elif any(
            self._before(at, column) is None and self._now(at, column) is not None
            for at in (row, row + 1)
            for column in columns
        ):
            self.left_out |= {
                (row, column)
                for column in columns
                if any(self._now(at, column) is not None for at in (row, row + 1))
            }

    def _end(self, area: Bounds, printed: bool) -> int:
        top, bottom = area[1], area[3]
        # Most ranges end somewhere else.
        columns = self._columns(area)
        if not any(self._written(bottom + 1, column) for column in columns):
            return bottom
        width = self._filled(bottom, columns, self._before)
        if not width:
            return bottom
        above: list[int] = []
        row = top - 1
        while row > 0 and len(above) < 2 and (count := self._filled(row, columns, self._before)):
            # A line with a single text over several columns is the list's title, not its header.
            if count > 1 or len(columns) == 1:
                above.append(row)
            row -= 1
        if not printed and (len(above) > 1 or (top == bottom and not above)):
            self._look_below(bottom, bottom, columns, top)
            return bottom
        header = above[0] if above else top
        # A range that had the row of totals in it has it again after that row moved down.
        with_total = printed or (
            bottom - 1 > header
            and self._is_total(self._before, bottom, columns, header, bottom - 1)
        )
        last = bottom
        while True:
            row = last + 1
            if not any(self._written(row, column) for column in columns) or any(
                self._merged(row, column) for column in columns
            ):
                break
            # A single text below a list is a note, not one more row of it.
            if self._filled(row, columns, self._now) < min(2, width):
                break
            if (
                self._filled(row, columns, self._before)
                and not self._is_total(self._before, row, columns, header, bottom)
                and not self._made_room(row, columns, width)
            ):
                break  # Something else stood here.
            total = self._is_total(self._now, row, columns, header, last)
            if total and not with_total:
                break
            last = row
            if total:
                break
        # Tax and a grand total below the total are printed with it.
        while (
            printed
            and last > bottom
            and any(self._written(last + 1, column) for column in columns)
            and not any(self._merged(last + 1, column) for column in columns)
            and self._filled(last + 1, columns, self._now) > 1
        ):
            last += 1
        self._look_below(bottom, last, columns, header)
        return last

    def _made_room(self, row: int, columns: range, width: int) -> bool:
        """Whether a note that stood here now stands unchanged below the rows written in between."""
        note = [self._before(row, column) for column in columns]
        # More than a note can be a row of a list that the range covers only a part of.
        if sum(value is not None for value in note) >= min(2, width):
            return False
        below = row + 1
        while any(self._written(below, column) for column in columns):
            if [self._now(below, column) for column in columns] == note:
                return True
            below += 1
        return False


def one_area(text: str) -> Bounds | None:
    """The bounds of a name or a print area that is a single range."""
    place = _PLACE.fullmatch(text)
    return None if place is None else range_boundaries(place["area"])


def printed_with(wish: Bounds, before: Bounds, now: Bounds) -> str:
    """The print area that holds what an edit asked for and what it has grown to by itself."""
    if any(wish[at] > before[at] or wish[at + 2] < before[at + 2] for at in (0, 1)):
        raise ValueError("The extended print area must include the whole original area")
    left, top = (min(wish[at], now[at]) for at in (0, 1))
    right, bottom = (max(wish[at], now[at]) for at in (2, 3))
    return f"{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}"


def _with_end(area: str, last: int) -> str:
    first, _, end = area.partition(":")
    return f"{first}:{re.sub(r'[0-9]+$', str(last), end or first)}"


def _cells_of(rule) -> str:
    own = rule.find("{*}sqref")
    return (rule.get("sqref") if own is None else own.text) or ""


class Growth:
    """Carries the ranges of a workbook along with its lists; ``grown`` says which."""

    def __init__(self, lists: dict[str, Lists]) -> None:
        self._lists = {name.casefold(): found for name, found in lists.items()}
        self.grown: list[dict] = []

    def said(self) -> list[dict]:
        """What an edit's result says of it: a few of many."""
        more = len(self.grown) - _MAX_SHOWN
        return self.grown[:_MAX_SHOWN] + ([{"more": more}] if more > 0 else [])

    def new_cells(self, before: dict[tuple[str, int, int], object]) -> list[tuple[str, int, int]]:
        """Those of the cells an edit wrote that were empty, given what each held. What moved down
        below a list that grew isn't new: nothing has to take it along."""
        return [
            (name, row, column)
            for (name, row, column), value in before.items()
            if value is None
            and not ((found := self._lists.get(name.casefold())) and (row, column) in found.below)
        ]

    def left_out(self) -> list[tuple[str, int, int]]:
        """The cells an edit wrote directly below a list that may be one more row of it."""
        return [
            (found.sheet, *place)
            for found in self._lists.values()
            for place in sorted(found.left_out)
        ]

    def _note(self, sheet: str, what: str, area: str) -> None:
        self.grown.append({"sheet": sheet, "what": what, "range": area.replace("$", "")})

    def _area(self, area: str, sheet: str, *, printed: bool = False) -> str:
        """The area as it is now, in the same notation."""
        found = self._lists.get(sheet.casefold())
        if found is None or not _AREA.fullmatch(area):
            return area
        bounds = range_boundaries(area)
        last = found.end(bounds, printed=printed)
        return area if last == bounds[3] else _with_end(area, last)

    def places(self, text: str, sheet: str, *, printed: bool = False) -> str:
        """A name or a source that consists of ranges, with those that grew. Any formula with more
        in it stays as it is: what it means is its writer's."""
        equals = "=" if text.startswith("=") else ""
        rest = text[len(equals) :]
        found = list(_PLACE.finditer(rest))
        if not found or ",".join(place.group() for place in found) != rest:
            return text
        parts = []
        for place in found:
            named = (place["quoted"] or "").replace("''", "'") or place["plain"] or sheet
            before = place.group()[: place.start("area") - place.start()]
            area = place["area"]
            left, top, right, bottom = range_boundaries(area)
            # One cell alone, such as a rate, is no list yet.
            grows = top < bottom or (printed and left < right)
            parts.append(before + (self._area(area, named, printed=printed) if grows else area))
        return equals + ",".join(parts)

    def _areas(self, text: str, sheet: str, others: list[str]) -> str:
        """The areas of a rule: grown, unless one of its own or of ``others`` holds the new rows."""
        areas = text.split()
        result = []
        for area in areas:
            new = self._area(area, sheet)
            if new != area:
                left, _, right, last = range_boundaries(new)
                first = range_boundaries(area)[3] + 1
                taken = (range_boundaries(other) for other in [*areas, *others] if other != area)
                if any(
                    one[0] <= right and one[2] >= left and one[1] <= last and one[3] >= first
                    for one in taken
                    if None not in one
                ):
                    new = area
            result.append(new)
        return " ".join(result)

    def _same_rows(self, formula: str, old: str, new: str) -> str:
        """A rule's formula whose fixed ranges have the very rows the rule had, as in
        COUNTIF($A$2:$A$5,A2)>1, with the rows it has now."""
        rows = {}
        for one, other in zip(old.split(), new.split(), strict=True):
            _, top, _, bottom = range_boundaries(one)
            rows[str(top), str(bottom)] = str(range_boundaries(other)[3])

        def grow(found: re.Match) -> str:
            left, top, right, bottom = found.groups()
            return left + top + right + rows.get((top, bottom), bottom)

        # What stands in quotes is text, or a sheet's name.
        parts = re.split(r"(\"[^\"]*\"|'[^']*'!\S*)", formula)
        return "".join(part if at % 2 else _FIXED.sub(grow, part) for at, part in enumerate(parts))

    def sheet(self, name: str, root) -> bool:
        """Carry along a sheet's filter and its rules, in its XML. Whether anything changed."""
        changed = False
        chosen = root.find(NS + "autoFilter")
        if chosen is not None and chosen.get("ref"):
            new = self._area(chosen.get("ref"), name)
            if new != chosen.get("ref"):
                chosen.set("ref", new)
                self._note(name, "filter", new)
                changed = True
        # Two rules for what may be entered in one cell would damage the file.
        entered = {holder: _cells_of(holder).split() for holder in root.iter("{*}dataValidation")}
        for holder in root.iter("{*}conditionalFormatting", "{*}dataValidation"):
            of_cells = etree.QName(holder).localname == "conditionalFormatting"
            # Excel keeps newer kinds of both in an extension, with their cells in an element.
            own = holder.find("{*}sqref")
            old = _cells_of(holder)
            if not old:
                continue
            others = (
                []
                if of_cells
                else [a for h, found in entered.items() if h is not holder for a in found]
            )
            new = self._areas(old, name, others)
            if new != old:
                if own is None:
                    holder.set("sqref", new)
                else:
                    own.text = new
                what = "conditional format" if of_cells else "rule for what may be entered"
                if not of_cells and holder.get("type") == "list":
                    what = "drop-down list"
                self._note(name, what, new)
                changed = True
            for formula in holder.iter("{*}formula", "{*}formula1", "{*}formula2", "{*}f"):
                if not formula.text or not formula.text.strip():
                    continue
                text = self._same_rows(formula.text, old, new) if new != old else formula.text
                if not of_cells and holder.get("type") == "list":
                    source = self.places(text, name)
                    if source != text:
                        self._note(name, f"source of the drop-down list in {new}", source)
                        text = source
                if text != formula.text:
                    formula.text = text
                    changed = True
        return changed

    def names(self, workbook, sheets: list[str]) -> bool:
        """Carry along the names of a workbook, which its print areas and filters are too."""
        changed = False
        for item in workbook.iterfind(f"{NS}definedNames/{NS}definedName"):
            name, text = item.get("name") or "", item.text or ""
            place = item.get("localSheetId")
            own = sheets[int(place)] if place and int(place) < len(sheets) else ""
            printed = name == "_xlnm.Print_Area"
            if name.startswith("_xlnm.") and name not in (
                "_xlnm.Print_Area",
                "_xlnm._FilterDatabase",
            ):
                continue
            new = self.places(text, own, printed=printed)
            if new == text:
                continue
            item.text = new
            changed = True
            if name != "_xlnm._FilterDatabase":  # The filter itself is named already.
                area = new.rpartition("!")[2] if printed else new
                self._note(own, "print area" if printed else f"name {name}", area)
        return changed

    def chart(self, sheet: str, root) -> bool:
        """Carry along a chart on ``sheet``: all of its columns of cells together, or none."""
        new: list[tuple] = []
        lengths = set()
        for formula in root.iter(_CHART + "f"):
            holder = formula.getparent()
            if etree.QName(holder.getparent()).localname in ("tx", "errBars"):
                continue
            text = formula.text or ""
            place = _PLACE.fullmatch(text)
            if place is None:
                return False
            left, top, right, bottom = range_boundaries(place["area"])
            grown = self.places(text, sheet)
            several = holder.tag == _CHART + "multiLvlStrRef"
            if left != right and not several and grown != text:
                return False  # A series along a row, whose cells are one record.
            last = range_boundaries(_PLACE.fullmatch(grown)["area"])[3]
            lengths.add((last - top, last - bottom))
            new.append((holder, formula, grown, (left, bottom + 1, last)))
        if len(lengths) != 1 or not next(iter(lengths))[1]:
            return False
        for holder, formula, grown, (column, first, last) in new:
            place = _PLACE.fullmatch(grown)
            named = (place["quoted"] or "").replace("''", "'") or place["plain"] or sheet
            formula.text = grown
            self._shown_values(holder, self._lists[named.casefold()], column, first, last)
        title = root.find(f"{_CHART}chart/{_CHART}title")
        words = "" if title is None else "".join(title.itertext("{*}t")).strip()
        self._note(sheet, f"chart {words}".strip(), ", ".join(dict.fromkeys(n[2] for n in new)))
        return True

    @staticmethod
    def _shown_values(holder, found: Lists, column: int, first: int, last: int) -> None:
        """Add the new cells to the values a chart keeps, which readers without a calculation of
        their own show. A formula's result isn't known yet; its place stays empty until then."""
        kept = next(iter(holder.iterfind("{*}numCache")), None)
        text = kept is None
        if text:
            kept = next(iter(holder.iterfind("{*}strCache")), None)
        if kept is None:
            for levels in holder.findall(_CHART + "multiLvlStrCache"):
                holder.remove(levels)
            return
        count = kept.find(_CHART + "ptCount")
        if count is None:
            return
        start = int(count.get("val"))
        count.set("val", str(start + last - first + 1))
        beside = ([count, *kept.findall(_CHART + "pt")])[-1]
        for offset, row in enumerate(range(first, last + 1)):
            value = found._now(row, column)
            is_number = isinstance(value, int | float) and not isinstance(value, bool)
            if value is None or str(value).startswith("=") or not (text or is_number):
                continue
            point = etree.Element(_CHART + "pt", idx=str(start + offset))
            etree.SubElement(point, _CHART + "v").text = str(value)
            beside.addnext(point)
            beside = point
