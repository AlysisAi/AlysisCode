"""The results of a new workbook's simple formulas, to be saved with them.

Excel and other spreadsheet programs calculate every formula when they open a workbook. A preview
(on a phone, in a mail or in the chat) only shows the results saved in the file, so a total would
look empty there. This works out arithmetic and the functions of everyday tables (totals,
averages, conditions, dates) the way Excel does; a formula it can't be sure of gets no result,
never a guess.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Callable, Mapping
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from typing import Any

MAX_CELLS = 200_000
LAST_COLUMN, LAST_ROW = 16_384, 1_048_576
# How many times cells are looked up for one workbook: running totals over long columns add up.
_MAX_READS = 2_000_000
_MAX_TEXT = 32_767
_MAX_DEPTH = 60
_BINARY = (("=", "<>", "<", ">", "<=", ">="), ("&",), ("+", "-"), ("*", "/"), ("^",))

Cell = tuple[str, int, int]


class _NoResult(Exception):
    pass


class _DividesByZero(_NoResult):
    """Certainly #DIV/0!, not only a result that can't be told here."""


def _fails(value: Any) -> bool:
    return isinstance(value, type) and issubclass(value, _NoResult)


class _Day(int):
    """A date, as the number of days Excel keeps it as. It is no plain number in a sum here.
    A time, a length of time and a date with a time are plain numbers with a part of a day."""


# Excel counts days from here; before March 1900 it counts one that never was.
_DAY_ZERO = date(1899, 12, 30)
_FIRST_DAY = 61


class FormulaResults:
    """``read`` gives the value of a cell: None, text, a number, a yes/no or, for one that holds a
    formula, ``(formula,)``. A date can also be given as one; a time is given as its number.
    ``last_cell`` gives the last row and column a sheet uses, for ranges
    of whole columns or rows."""

    def __init__(
        self,
        read: Callable[[str, int, int], Any],
        last_cell: Callable[[str], tuple[int, int]] | None = None,
    ) -> None:
        self._read = read
        self._last_cell = last_cell
        self._known: dict[Cell, Any] = {}
        self._open: set[Cell] = set()
        self._reads = 0

    def of(self, sheet: str, row: int, column: int) -> Any:
        """The result of the formula in this cell, or None when it can't be told."""
        try:
            return self._cell((sheet.casefold(), row, column))
        except _NoResult:
            return None

    def divides_by_zero(self, sheet: str, row: int, column: int) -> bool:
        """Whether the formula in this cell certainly shows #DIV/0!."""
        try:
            self._cell((sheet.casefold(), row, column))
        except _NoResult as exc:
            return isinstance(exc, _DividesByZero)
        return False

    def _cell(self, cell: Cell) -> Any:
        self._reads += 1
        if self._reads > _MAX_READS:
            raise _NoResult
        if cell in self._known:
            if _fails(self._known[cell]):
                raise self._known[cell]
            return self._known[cell]
        value = self._read(*cell)
        if isinstance(value, date):
            days = (value - _DAY_ZERO).days
            if days < _FIRST_DAY:
                raise _NoResult
            return _Day(days)
        if not isinstance(value, tuple):
            return value
        if cell in self._open or len(self._open) >= _MAX_DEPTH:
            raise _NoResult
        self._open.add(cell)
        try:
            result = _Expression(value[0], cell[0], self._cell, self._last_cell).result()
        except (_NoResult, ArithmeticError, RecursionError) as exc:
            # Also for numbers too large to work with, and for formulas nested too deep.
            failure = _DividesByZero if isinstance(exc, _DividesByZero) else _NoResult
            self._known[cell] = failure
            raise failure from None
        finally:
            self._open.discard(cell)
        self._known[cell] = result
        return result


def misplaced_reference(
    formula: str, cell: Cell, last_cells: Mapping[str, tuple[int, int]]
) -> str | None:
    """What is certainly wrong with where a formula points, or None.

    ``last_cells`` gives the last row and column of each sheet by its case-folded name. A range may
    run past them, since rows can be added later. A single cell there is an off-by-some mistake that
    otherwise shows as a wrong total, not as an error.
    """
    from openpyxl.formula import Tokenizer
    from openpyxl.utils.cell import get_column_letter

    own_sheet, own_row, own_column = cell[0].casefold(), *cell[1:]
    functions: list[str] = []
    for token in Tokenizer(formula).items:
        if token.type == "FUNC":
            functions.append(token.value) if token.subtype == "OPEN" else functions.pop()
        if (token.type, token.subtype) != ("OPERAND", "RANGE"):
            continue
        sheet, reference = sheet_and_cells(token.value, own_sheet)
        try:
            left, top, right, bottom = area_of(reference)
        except ValueError:
            continue
        # These say where or what a cell is, or start from it, without counting what is in it.
        counted = not functions or functions[-1].upper() not in {
            "ROW(",
            "ROWS(",
            "COLUMN(",
            "COLUMNS(",
            "OFFSET(",
            "CELL(",
            "ISREF(",
            "ISFORMULA(",
            "_XLFN.ISFORMULA(",
        }
        if (
            counted
            and sheet == own_sheet
            and (left or 1) <= own_column <= (right or own_column)
            and (top or 1) <= own_row <= (bottom or own_row)
        ):
            return f"it counts its own cell in {token.value}"
        last_row, last_column = last_cells.get(sheet, (0, 0))
        if counted and last_row and None not in (left, top) and (left, top) == (right, bottom):
            if top > last_row or left > last_column:
                last = f"{get_column_letter(last_column)}{last_row}"
                return f"{token.value} is empty, because that sheet ends at {last}"
    return None


def sheet_and_cells(reference: str, own_sheet: str) -> tuple[str, str]:
    """The case-folded sheet a reference names, or the formula's own, and its cells."""
    if "!" not in reference:
        return own_sheet, reference
    sheet, cells = reference.rsplit("!", 1)
    if sheet.startswith("'"):
        sheet = sheet[1:-1].replace("''", "'")
    return sheet.casefold(), cells


def area_of(reference: str) -> tuple[int | None, int | None, int | None, int | None]:
    """The first column and row and the last ones of a reference written as cells: A1, $A$1:B2,
    A:C or 1:3, which leaves out its rows or columns. A name raises ValueError, also one that
    openpyxl takes for a column (Qty, VAT) or for a cell no sheet has (XYZ1)."""
    from openpyxl.utils.cell import range_boundaries

    area = left, top, right, bottom = range_boundaries(reference)
    if ":" not in reference and None in area:
        raise ValueError(f"{reference} is a name")
    if 0 in area or (right or 0) > LAST_COLUMN or (bottom or 0) > LAST_ROW:
        raise ValueError(f"{reference} is outside of a sheet")
    return area


class _Range(list):
    """The cells a range names, row by row, for a function that takes ranges."""

    columns = 1
    # A whole column or row: what follows the last used cell is empty and left out here.
    goes_on = False

    def as_large_as(self, other: Any) -> bool:
        return (
            isinstance(other, _Range) and len(self) == len(other) and self.columns == other.columns
        )


class _Expression:
    def __init__(
        self,
        formula: str,
        sheet: str,
        cell: Callable[[Cell], Any],
        last_cell: Callable[[str], tuple[int, int]] | None,
    ) -> None:
        from openpyxl.formula import Tokenizer

        self._tokens = [t for t in Tokenizer(formula).items if t.type != "WHITE-SPACE"]
        self._at = 0
        self._sheet = sheet
        self._cell = cell
        self._last_cell = last_cell

    def result(self) -> Any:
        value = self._scalar(self._binary(0))
        if self._at != len(self._tokens):
            raise _NoResult
        # A formula that only names an empty cell shows 0.
        return 0 if value is None else value

    def _argument(self) -> Any:
        """A function's next argument, or the kind of _NoResult itself: IF may never need it."""
        start = self._at
        try:
            return self._binary(0)
        except _NoResult as exc:
            self._at, depth = start, 0
            while self._at < len(self._tokens):
                token = self._tokens[self._at]
                if depth == 0 and (token.type == "SEP" or token.subtype == "CLOSE"):
                    return type(exc)
                depth += {"OPEN": 1, "CLOSE": -1}.get(token.subtype, 0)
                self._at += 1
            raise

    def _next(self, *kinds: tuple[str, str]) -> Any:
        if self._at < len(self._tokens):
            token = self._tokens[self._at]
            if (token.type, token.subtype) in kinds:
                self._at += 1
                return token
        return None

    def _binary(self, level: int) -> Any:
        if level == len(_BINARY):
            return self._unary()
        left = self._binary(level + 1)
        while (
            self._at < len(self._tokens)
            and self._tokens[self._at].type == "OPERATOR-INFIX"
            and self._tokens[self._at].value in _BINARY[level]
        ):
            operator = self._tokens[self._at].value
            self._at += 1
            left = _apply(operator, self._scalar(left), self._scalar(self._binary(level + 1)))
        return left

    def _unary(self) -> Any:
        if (sign := self._next(("OPERATOR-PREFIX", ""))) is not None:
            value = _number(self._scalar(self._unary()))
            return -value if sign.value == "-" else value
        value = self._operand()
        while self._next(("OPERATOR-POSTFIX", "")) is not None:
            value = _number(self._scalar(value)) / 100
        return value

    def _operand(self) -> Any:
        if self._next(("PAREN", "OPEN")) is not None:
            value = self._scalar(self._binary(0))
            if self._next(("PAREN", "CLOSE")) is None:
                raise _NoResult
            return value
        if (token := self._next(("OPERAND", "NUMBER"))) is not None:
            number = _finite(float(token.value))
            return int(number) if token.value.isdigit() else number
        if (token := self._next(("OPERAND", "TEXT"))) is not None:
            return token.value[1:-1].replace('""', '"')
        if (token := self._next(("OPERAND", "LOGICAL"))) is not None:
            return token.value.upper() == "TRUE"
        if (token := self._next(("OPERAND", "RANGE"))) is not None:
            return self._named(token.value)
        if (token := self._next(("FUNC", "OPEN"))) is not None:
            # A file stores the functions newer than Excel 2007 with this prefix.
            return self._function(token.value[:-1].upper().removeprefix("_XLFN."))
        raise _NoResult

    def _named(self, reference: str) -> _Range:
        sheet, reference = sheet_and_cells(reference, self._sheet)
        try:
            left, top, right, bottom = area_of(reference)
        except ValueError:
            raise _NoResult from None
        goes_on = None in (left, top, right, bottom)
        if goes_on:
            if self._last_cell is None:
                raise _NoResult
            last_row, last_column = self._last_cell(sheet)
            left, top = left or 1, top or 1
            right, bottom = right or max(left, last_column), bottom or max(top, last_row)
        if (right - left + 1) * (bottom - top + 1) > MAX_CELLS:
            raise _NoResult
        cells = _Range(
            self._cell((sheet, row, column))
            for row in range(top, bottom + 1)
            for column in range(left, right + 1)
        )
        cells.columns = right - left + 1
        cells.goes_on = goes_on
        return cells

    @staticmethod
    def _scalar(value: Any) -> Any:
        if isinstance(value, _Range):
            if len(value) != 1:
                raise _NoResult
            return value[0]
        return value

    def _function(self, name: str) -> Any:
        arguments: list[Any] = []
        if self._next(("FUNC", "CLOSE")) is None:
            while True:
                arguments.append(self._argument())
                if self._next(("SEP", "ARG")) is None:
                    break
            if self._next(("FUNC", "CLOSE")) is None:
                raise _NoResult
        if name == "IF" and len(arguments) in (2, 3):
            if _fails(arguments[0]):
                raise arguments[0]
            chosen = arguments[1:] if _truth(self._scalar(arguments[0])) else arguments[2:]
            # Without a third argument Excel shows FALSE.
            value = self._scalar(chosen[0]) if chosen else False
            if _fails(value):
                raise value
            return value
        if name == "IFS" and arguments and len(arguments) % 2 == 0:
            for condition, value in zip(arguments[::2], arguments[1::2], strict=True):
                if _fails(condition):
                    break
                if _truth(self._scalar(condition)):
                    if _fails(value):
                        break
                    return self._scalar(value)
            raise _NoResult
        if name == "IFERROR" and len(arguments) == 2 and arguments[0] is not _NoResult:
            value = self._scalar(arguments[_fails(arguments[0])])
            if _fails(value):
                raise value
            return value
        if failed := next(filter(_fails, arguments), None):
            raise failed if name in _SHOW_ERRORS else _NoResult
        if name in {"SUM", "PRODUCT", "AVERAGE", "MIN", "MAX", "COUNT", "MEDIAN"} and arguments:
            numbers = _numbers(arguments)
            if name == "COUNT":
                return len(numbers)
            if name == "SUM":
                return _total(numbers)
            if not numbers:
                if name in ("AVERAGE", "MEDIAN"):
                    raise _DividesByZero if name == "AVERAGE" else _NoResult
                return 0
            if name == "MEDIAN":
                return _finite(statistics.median(numbers))
            if name == "AVERAGE":
                return _finite(math.fsum(numbers) / len(numbers))
            if name == "PRODUCT":
                return _finite(math.prod(numbers))
            return min(numbers) if name == "MIN" else max(numbers)
        if name in _CONDITIONAL:
            return _conditional(name, arguments)
        if name == "SUMPRODUCT" and arguments:
            first = arguments[0]
            if not isinstance(first, _Range) or not all(map(first.as_large_as, arguments)):
                raise _NoResult
            if any(isinstance(value, _Day) for item in arguments for value in item):
                raise _NoResult
            # Text and empty cells count as 0.
            return _total(
                [
                    math.prod(v if type(v) in (int, float) else 0 for v in values)
                    for values in zip(*arguments, strict=True)
                ]
            )
        if name == "COUNTA" and arguments:
            values = [v for a in arguments for v in (a if isinstance(a, _Range) else [a])]
            if "" in values:
                raise _NoResult
            return sum(value is not None for value in values)
        if name in ("AND", "OR") and arguments:
            if any(isinstance(item, _Range) and len(item) != 1 for item in arguments):
                raise _NoResult
            conditions = [self._scalar(item) for item in arguments]
            if None in conditions:  # Excel passes over an empty cell here.
                raise _NoResult
            return (all if name == "AND" else any)([_truth(value) for value in conditions])
        if name == "NOT" and len(arguments) == 1:
            return not _truth(self._scalar(arguments[0]))
        if name == "DATE" and len(arguments) == 3:
            parts = [_number(self._scalar(item)) for item in arguments]
            try:  # Excel also takes month 13 or day 0; that is left to it.
                days = (date(*parts) - _DAY_ZERO).days
            except (TypeError, ValueError, OverflowError):
                raise _NoResult from None
            if days < _FIRST_DAY:
                raise _NoResult
            return _Day(days)
        if name in ("YEAR", "MONTH", "DAY") and len(arguments) == 1:
            day = self._scalar(arguments[0])
            if not isinstance(day, _Day):
                raise _NoResult
            try:
                return getattr(_DAY_ZERO + timedelta(days=day), name.lower())
            except OverflowError:
                raise _NoResult from None
        if name in ("NETWORKDAYS", "DAYS"):
            return self._days(name, arguments)
        if name in ("ABS", "INT") and len(arguments) == 1:
            value = _number(self._scalar(arguments[0]))
            if name == "ABS":
                return abs(value)
            if _nearly(value, round(value)):
                raise _NoResult
            return math.floor(value)
        if name == "MOD" and len(arguments) == 2:
            value, divisor = (_number(self._scalar(item)) for item in arguments)
            if divisor == 0:
                raise _DividesByZero
            times = value / divisor
            if float in (type(value), type(divisor)) and math.isclose(
                times, round(times), rel_tol=1e-14
            ):
                raise _NoResult
            return _finite(value - divisor * math.floor(times))
        if name in _ROUNDING and len(arguments) == 2:
            value, digits = (_number(self._scalar(item)) for item in arguments)
            if digits != int(digits) or not -15 <= digits <= 15:
                raise _NoResult
            step = Decimal(1).scaleb(-int(digits))
            steps = Decimal(repr(value)) / step
            # Just beside the point where it turns, which way it goes hangs on the last digits.
            turn = Decimal("0.5") if name == "ROUND" else 0
            nearest = (steps - turn).to_integral_value() + turn
            if 0 < abs(steps - nearest) <= Decimal("1e-14") * max(1, abs(steps)):
                raise _NoResult
            return float(steps.quantize(Decimal(1), _ROUNDING[name]) * step)
        raise _NoResult

    def _days(self, name: str, arguments: list[Any]) -> int:
        days = [self._scalar(item) for item in arguments[:2]]
        if len(days) != 2 or not all(isinstance(day, _Day) for day in days):
            raise _NoResult
        if name == "DAYS":
            if len(arguments) != 2:
                raise _NoResult
            return int(days[0]) - int(days[1])
        first, last = days
        off = arguments[2:]
        if len(off) > 1 or not all(isinstance(item, _Range) for item in off):
            raise _NoResult
        free = {day for item in off for day in item if day is not None}
        if first > last or last - first > MAX_CELLS or not all(isinstance(d, _Day) for d in free):
            raise _NoResult
        return sum(
            (_DAY_ZERO + timedelta(days=day)).weekday() < 5 and day not in free
            for day in range(first, last + 1)
        )


_ROUNDING = {"ROUND": ROUND_HALF_UP, "ROUNDUP": ROUND_UP, "ROUNDDOWN": ROUND_DOWN}
# These show the error of a cell they work with; COUNT, ISERROR and others don't.
_SHOW_ERRORS = _ROUNDING.keys() | {
    *("SUM", "PRODUCT", "AVERAGE", "MIN", "MAX", "MEDIAN", "SUMPRODUCT", "ABS", "INT", "NOT"),
}
_CONDITIONAL = {"SUMIF", "SUMIFS", "COUNTIF", "COUNTIFS", "AVERAGEIF", "AVERAGEIFS"}


def _conditional(name: str, arguments: list[Any]) -> int | float:
    """SUMIF and its family: the cells whose neighbours meet every condition."""
    counts = name.startswith("COUNT")
    if name.endswith("IFS"):
        values = None if counts else arguments.pop(0)
        pairs = list(zip(arguments[::2], arguments[1::2], strict=False))
        complete = len(arguments) % 2 == 0
    else:
        pairs = [tuple(arguments[:2])]
        values = arguments[2] if len(arguments) == 3 else arguments[0] if arguments else None
        complete = len(arguments) == 2 or (len(arguments) == 3 and not counts)
    if not pairs or not complete:
        raise _NoResult
    sized = pairs[0][0]
    if not isinstance(sized, _Range) or not all(sized.as_large_as(cells) for cells, _ in pairs):
        raise _NoResult
    if not counts and not sized.as_large_as(values):
        raise _NoResult
    tests = [(cells, _condition(criterion)) for cells, criterion in pairs]
    chosen = [
        index for index in range(len(sized)) if all(test(cells[index]) for cells, test in tests)
    ]
    if counts:
        if sized.goes_on and all(test(None) for _, test in tests):
            raise _NoResult
        return len(chosen)
    numbers = _numbers([_Range(values[index] for index in chosen)])
    if name.startswith("AVERAGE"):
        if not numbers:
            raise _DividesByZero
        return _finite(math.fsum(numbers) / len(numbers))
    return _total(numbers)


def _condition(criterion: Any) -> Callable[[Any], bool]:
    """What a cell must be for a condition such as 5, "Rent" or ">=100"."""
    if isinstance(criterion, _Range):
        criterion = _Expression._scalar(criterion)
    operator, wanted = "=", criterion
    if isinstance(criterion, str):
        operator, wanted = re.fullmatch(r"(<=|>=|<>|<|>|=)?(.*)", criterion, re.DOTALL).groups()
        operator = operator or "="
        try:
            wanted = float(wanted) if re.fullmatch(r"-?\d+(\.\d+)?", wanted) else wanted
        except ValueError:
            raise _NoResult from None
        if isinstance(wanted, str) and (not wanted or re.search(r"[*?~]", wanted)):
            raise _NoResult
    if type(wanted) in (int, float):
        if operator == "<>":
            raise _NoResult

        def number(cell: Any) -> bool:
            # Text that reads as a number, and dates, can meet such a condition too.
            if isinstance(cell, _Day) or (isinstance(cell, str) and re.search(r"\d", cell)):
                raise _NoResult
            if type(cell) not in (int, float):
                return False
            if _nearly(cell, wanted):
                raise _NoResult
            return _apply(operator, cell, wanted)

        return number
    if not isinstance(wanted, str) or operator not in ("=", "<>"):
        raise _NoResult
    # Text such as "3/4" or "50%" can stand for a number or a date.
    if re.fullmatch(r"[\d\W]+", wanted) or wanted.casefold() in ("true", "false"):
        raise _NoResult

    def text(cell: Any) -> bool:
        same = isinstance(cell, str) and _same_text(cell, wanted)
        return same == (operator == "=")

    return text


def _truth(value: Any) -> bool:
    if value is None:
        return False
    if type(value) not in (int, float, bool):
        raise _NoResult
    return bool(value)


def _numbers(arguments: list[Any]) -> list[int | float]:
    """The numbers a function counts: in a range it passes over text, yes/no and empty cells."""
    numbers = []
    for item in arguments:
        if isinstance(item, _Range):
            for value in item:
                if type(value) in (int, float):
                    numbers.append(value)
                elif value is not None and type(value) not in (str, bool):
                    # A date counts as a number in Excel.
                    raise _NoResult
        else:
            numbers.append(_number(item))
    return numbers


def _total(numbers: list[Any]) -> int | float:
    whole = all(type(number) is int for number in numbers)
    if whole or not numbers:
        return _finite(sum(numbers))
    return _difference(math.fsum(numbers), numbers)


def _same_text(one: str, other: str) -> bool:
    """Whether Excel takes two texts for the same, whatever their capitals."""
    if one == other or (one.isascii() and other.isascii()):
        return one.lower() == other.lower()
    if one.casefold() == other.casefold():
        # Its rules for the capitals of other alphabets are not quite these.
        raise _NoResult
    return False


def _number(value: Any) -> int | float:
    if value is None:
        return 0
    if type(value) not in (int, float):
        raise _NoResult
    return value


def _finite(value: int | float) -> int | float:
    # Past this size Excel keeps fewer digits than a number here.
    if abs(value) >= 1e15 or not math.isfinite(value):
        raise _NoResult
    return value


def _nearly(one: float, other: float) -> bool:
    """Whether two numbers differ only past the 15 digits Excel goes by, as 0.1 + 0.2 and 0.3."""
    return one != other and math.isclose(one, other, rel_tol=1e-14)


def _difference(value: int | float, parts: list[Any]) -> int | float:
    # What is left of numbers that cancel out is nothing in Excel, but not in every place.
    if value != 0 and type(value) is float and abs(value) < 1e-14 * max(map(abs, parts)):
        raise _NoResult
    return _finite(value)


def _apply(operator: str, left: Any, right: Any) -> Any:
    if operator == "&":
        parts = ["" if part is None else part for part in (left, right)]
        # How Excel writes out a fraction, a date or a yes/no depends on more than its value.
        if not all(type(part) in (str, int) for part in parts):
            raise _NoResult
        text = f"{parts[0]}{parts[1]}"
        if len(text) > _MAX_TEXT:  # More than a cell holds.
            raise _NoResult
        return text
    if operator in ("=", "<>") and (isinstance(left, str) or isinstance(right, str)):
        pair = ["" if side is None else side for side in (left, right)]
        if not all(isinstance(side, str) for side in pair):
            raise _NoResult
        return _same_text(*pair) == (operator == "=")
    if isinstance(left, _Day) or isinstance(right, _Day):
        return _with_days(operator, left, right)
    left, right = _number(left), _number(right)
    if operator == "+":
        return _difference(left + right, [left, right])
    if operator == "-":
        return _difference(left - right, [left, right])
    if operator == "*":
        return _finite(left * right)
    if operator == "/":
        if right == 0:
            raise _DividesByZero
        return _finite(left / right)
    if operator == "^":
        if (left < 0 and right != int(right)) or (left == 0 and right <= 0) or abs(right) > 1000:
            raise _NoResult
        try:
            return _finite(float(left) ** right)
        except OverflowError:
            raise _NoResult from None
    if type(left) is not type(right) or type(left) is float:
        if _nearly(left, right):
            if f"{left:.15g}" != f"{right:.15g}":
                raise _NoResult
            left = right
    return _compare(operator, left, right)


def _with_days(operator: str, left: Any, right: Any) -> Any:
    """Two dates or a date and a time compared, added or apart, or a date some whole days
    earlier or later."""
    if operator in ("+", "-") and type(right) is int or operator == "+" and type(left) is int:
        day = int(left) + (int(right) if operator == "+" else -int(right))
        if day < _FIRST_DAY:
            raise _NoResult
        return _Day(day)
    numbers = [int(side) if isinstance(side, _Day) else side for side in (left, right)]
    if operator in ("+", "-", *_BINARY[0]) and all(type(side) in (int, float) for side in numbers):
        return _apply(operator, *numbers)
    raise _NoResult


def _compare(operator: str, left: Any, right: Any) -> bool:
    return {
        "=": left == right,
        "<>": left != right,
        "<": left < right,
        ">": left > right,
        "<=": left <= right,
        ">=": left >= right,
    }[operator]


__all__ = ["FormulaResults", "area_of", "misplaced_reference", "sheet_and_cells"]
