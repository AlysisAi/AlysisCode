"""Stream stored worksheet cells while distinguishing a formula with no saved value."""

from dataclasses import dataclass

from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.formula.translate import TranslatorError
from openpyxl.worksheet._reader import FORMULA_TAG, VALUE_TAG, WorkSheetParser


@dataclass(frozen=True, slots=True)
class FormulaValue:
    expression: str | None = None
    saved_empty_text: bool = False

    def __str__(self) -> str:
        if self.saved_empty_text:
            return "[Formula returned empty text]"
        if self.expression:
            return f"[Formula without a saved result: {self.expression}]"
        return "[Formula without a saved result]"


class _SavedValueParser(WorkSheetParser):
    def parse_cell(self, element):
        cell = super().parse_cell(element)
        formula = element.find(FORMULA_TAG)
        if formula is None:
            return cell
        expression = formula.text
        if formula.get("t") == "shared" and formula.get("si") is not None and element.get("r"):
            # The master can have a cache even when a later member has none. The parser's
            # own shared-formula translator uses the original cell references, without execution.
            try:
                translated = self.parse_formula(element)
                expression = translated if translated != "=" else None
            except (TokenizerError, TranslatorError, ValueError):
                pass
        if cell["value"] is not None:
            if cell["value"] == "":
                cell["value"] = FormulaValue(saved_empty_text=True)
            return cell
        if element.get("t") == "str" and element.find(VALUE_TAG) is not None:
            cell["value"] = FormulaValue(saved_empty_text=True)
        else:
            cell["value"] = FormulaValue("=" + expression.removeprefix("=") if expression else None)
        return cell


def stored_rows(sheet):
    """Use the pinned openpyxl streaming parser once, with its usual type/date conversion.

    The public values_only iterator discards the formula tag before returning an empty
    cell and fabricates rows across all gaps. Actual row numbers come from the sheet XML.
    """
    book = sheet.parent
    with sheet._get_source() as source:
        parser = _SavedValueParser(
            source,
            sheet._shared_strings,
            data_only=True,
            epoch=book.epoch,
            date_formats=book._date_formats,
            timedelta_formats=book._timedelta_formats,
        )
        previous = 0
        for number, cells in parser.parse():
            if number > previous:
                yield number, sheet._get_row(cells, min_col=1, max_col=None, values_only=True)
                previous = number
