"""Printed tables as cells a workbook can calculate with: amounts as numbers, days as dates.

What a printed number means depends on where it was printed: 1.234 is a thousand in one country
and a little over one in another. Only the other numbers beside it tell. Where they don't, the
text stays as it is, and the result says so: a wrong number would look like a right one.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field

_AMOUNT = re.compile(
    r"(?P<open>\()?(?P<sign>[+\-−–])?(?P<digits>\d+(?:[.,' ’]\d+)*)(?P<after>-)?(?P<close>\))?"
    r"(?P<share>%)?"
)
_DAY = re.compile(r"(\d{1,4})([./-])(\d{1,2})\2(\d{1,4})")
_SPACES = "\u00a0\u202f\u2009\u2007"


@dataclass
class Findings:
    """What stayed text although it stands among numbers or dates."""

    unclear_numbers: list[str] = field(default_factory=list)
    unclear_dates: list[str] = field(default_factory=list)
    left_as_text: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Amount:
    digits: str
    negative: bool
    share: bool
    before: str
    behind: str


def _amount(text: str) -> _Amount | None:
    """A cell that holds one amount, with its currency beside it."""
    plain = "".join(" " if char in _SPACES else char for char in text.strip())
    match = re.fullmatch(
        r"(?P<lead>[+\-−–(]?)\s?(?P<before>[^\W\d_]{1,3}\.?|[^\w\s.,'’()+\-−–%*/#:;=]{1,2})?\s?"
        r"(?P<number>[(+\-−–]?\d.*?)\s?(?P<behind>[^\W\d_]{1,3}\.?|[^\w\s.,'’()+\-−–%*/#:;=]{1,2})?",
        plain,
    )
    if not match:
        return None
    before, behind = match["before"] or "", match["behind"] or ""
    if not all(_is_currency(mark) for mark in (before, behind) if mark) or (before and behind):
        return None
    number = match["lead"] + match["number"].strip()
    if match["lead"] == "(" and behind.endswith(")"):
        return None
    inner = _AMOUNT.fullmatch(re.sub(r"(?<=[+\-−–(])\s|\s(?=[%)])", "", number))
    if not inner or bool(inner["open"]) != bool(inner["close"]):
        return None
    if (inner["sign"] in tuple("-−–")) + bool(inner["after"]) + bool(inner["open"]) > 1:
        return None
    return _Amount(
        inner["digits"],
        inner["sign"] in tuple("-−–") or bool(inner["after"]) or bool(inner["open"]),
        bool(inner["share"]),
        before,
        behind,
    )


def _is_currency(mark: str) -> bool:
    return all(unicodedata.category(char) == "Sc" for char in mark) or bool(
        re.fullmatch(r"[A-Z]{3}", mark)
    )


def _decimal_sign(amounts: Iterable[_Amount]) -> str | None:
    """The sign before decimals, when some amount shows it: "." or ",", or "" for a conflict."""
    found = set()
    for amount in amounts:
        signs = re.findall(r"[.,]", amount.digits)
        if not signs:
            continue
        behind = re.split(r"[.,]", amount.digits)[-1]
        if len(set(signs)) == 2 or (len(signs) == 1 and len(behind) != 3):
            found.add(signs[-1])
        elif len(signs) > 1:
            found.add("," if signs[0] == "." else ".")  # 1.234.567: groups.
    return found.pop() if len(found) == 1 else "" if found else None


def _value(amount: _Amount, decimal: str | None):
    """The number and its places after the point; ``None`` when the text can mean two numbers."""
    digits = amount.digits
    signs = set(re.findall(r"[.,]", digits))
    if signs and not decimal:
        return None
    whole, _, behind = (
        digits.rpartition(decimal) if decimal and decimal in digits else (digits, "", "")
    )
    groups = re.split(r"[.,' ’]", whole)
    if (
        not behind.isdigit()
        and behind
        or (
            len(groups) > 1
            and (not 1 <= len(groups[0]) <= 3 or any(len(g) != 3 for g in groups[1:]))
        )
    ):
        return None
    plain = "".join(groups)
    if len(plain + behind) > 15:
        return None
    places = len(behind) + (2 if amount.share else 0)
    # Through its digits, not by dividing: 0.1 has to stay what a person would type.
    number = int(plain + behind)
    value = float(f"{number}e-{places}") if places else number
    return (-value if amount.negative else value), len(behind), len(groups) > 1


def _number_format(amount: _Amount, places: int, grouped: bool) -> str:
    shown = ("#,##0" if grouped else "0") + ("." + "0" * places if places else "")
    if amount.share:
        return shown + "%"
    if amount.before:
        return (
            f'"{amount.before}" {shown}' if amount.before.isalpha() else f'"{amount.before}"{shown}'
        )
    return f'{shown} "{amount.behind}"' if amount.behind else shown


def _dates(texts: list[str]) -> dict[str, dict] | None:
    """The days of a column; ``None`` when nothing tells which number is the month."""
    parts = {text: match for text in texts if (match := _DAY.fullmatch(text.strip()))}
    first = [int(match[1]) for match in parts.values() if len(match[1]) < 3]
    second = [int(match[3]) for match in parts.values() if len(match[1]) < 3]
    dotted = all(match[2] == "." for match in parts.values())
    day_first = dotted or any(number > 12 for number in first)
    month_first = any(number > 12 for number in second)
    if first and day_first == month_first:
        return None
    found = {}
    for text, match in parts.items():
        a, sign, b, c = match.groups()
        if len(a) == 4 and len(c) <= 2:
            year, month, day, shape = a, b, c, ("yyyy", "mm", "dd")
        elif len(c) == 4 and len(a) <= 2:
            year, month, day = (c, b, a) if day_first else (c, a, b)
            shape = ("dd", "mm", "yyyy") if day_first else ("mm", "dd", "yyyy")
        else:
            continue
        try:
            moment = datetime.date(int(year), int(month), int(day))
        except ValueError:
            continue
        if moment >= datetime.date(1900, 3, 1):
            style = {"number_format": sign.join(shape)}
            found[text] = {"value": moment.isoformat(), "format": style}
    return found


def typed(
    rows: list[list[str]], heading: int, decimal: str | None, findings: Findings
) -> list[list]:
    """The rows with numbers and dates in the columns that hold them; headings stay text."""
    result: list[list] = [[text or None for text in row] for row in rows]
    for column in range(len(rows[0])):
        body = [(index, rows[index][column]) for index in range(heading, len(rows))]
        texts = [text for _, text in body if text.strip()]
        if not texts:
            continue
        days = [text for text in texts if _DAY.fullmatch(text.strip())]
        if len(days) > len(texts) / 2:
            known = _dates(days)
            if known is None:
                findings.unclear_dates += days
            for index, text in body:
                if known and text in known:
                    result[index][column] = known[text]
                elif text.strip() and known is not None:
                    findings.left_as_text.append(text)
            continue
        amounts = {text: amount for text in texts if (amount := _amount(text))}
        numbers = [text for text in texts if text in amounts]
        if len(numbers) <= len(texts) / 2:
            continue
        if any(re.match(r"0\d", amounts[text].digits) for text in numbers):
            continue  # Codes, such as postcodes and article numbers.
        sign = decimal or _decimal_sign(amounts.values())
        values = {text: _value(amount, sign) for text, amount in amounts.items()}
        places = max((value[1] for value in values.values() if value), default=0)
        grouped = any(value[2] for value in values.values() if value)
        for index, text in body:
            if not text.strip() or text.strip() in {"-", "–", "—"}:
                continue
            if text not in amounts:
                findings.left_as_text.append(text)
            elif (value := values[text]) is None:
                findings.unclear_numbers.append(text)
            elif places and not value[1] and " " in amounts[text].digits:
                # Among amounts with decimals, 11 789 can be the first line of 11 789 428,49.
                findings.left_as_text.append(text)
            else:
                style = {"number_format": _number_format(amounts[text], places, grouped)}
                result[index][column] = {"value": value[0], "format": style}
    return result


def decimal_sign(tables: Iterable[list[list[str]]]) -> str | None:
    """The sign before decimals in a whole document, when all its tables agree."""
    amounts = (_amount(text) for rows in tables for row in rows for text in row if text)
    return _decimal_sign(amount for amount in amounts if amount) or None
