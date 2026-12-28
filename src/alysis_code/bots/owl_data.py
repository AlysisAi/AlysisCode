"""Data boundaries for Alysis Owls memory and routine runs."""

import json
import re
from bisect import bisect_right
from collections.abc import Iterator

# Look ahead from every digit group: a preceding number can pass the checksum
# with only part of the next one. Never take a slice of a longer digit run.
_NUMBER = re.compile(r"(?<!\d)(?=(\d(?:(?:[^\S\r\n\t]+|-)?\d){12,18})(?!\d))")
_SECURITY = re.compile(r"\b(?:cv[cv]2?|cid|security code)\b[\s:#=-]*(?:is\s+)?\d{3,4}(?!\d)", re.I)
_EXPIRY = re.compile(
    r"\b(?:exp(?:ir(?:y|es|ation))?(?: date)?\.?|valid thru)[\s:#=-]*(?:is\s+)?"
    r"(?P<month>\d{1,2})(?:\s*[/.-]\s*| )?(?:\d{4}|\d{2})(?!\d)",
    re.I,
)
_CODE = r"\d{3,4}(?!\d|[./-]\d)"
_DATE = r"(?P<month>\d{1,2})\s*[/.-]\s*(?:\d{4}|\d{2})(?!\d|[./-]\d)"
_GAP = r"(?:[^\S\r\n]|[,;])"
_ADJACENT = (
    rf"(?P<gap>{_GAP}*)"
    rf"(?:(?:(?P<before>{_CODE}){_GAP}+)?{_DATE}(?:{_GAP}+{_CODE})?|{_CODE})"
)
_DETAILS = re.compile(r"(?<=\[card removed\])" + _ADJACENT)
_CALENDAR = r"\d{4}[/.-]\d{1,2}[/.-]\d{1,2}(?!\d)"
_DATE_FIELD = re.compile(_CALENDAR + "|" + _DATE)
_NEXT_CALENDAR = re.compile(rf"(?:{_ADJACENT})?[^\S\r\n]+{_CALENDAR}")


def _redact_detail(match: re.Match[str]) -> str:
    if match["month"] and not 1 <= int(match["month"]) <= 12:
        if match.groupdict().get("before"):
            return match["gap"] + "[card removed]" + match.string[match.end("before") : match.end()]
        return match[0]
    return (match.groupdict().get("gap") or "") + "[card removed]"


# An IBAN (ISO 13616) as it is printed or typed: a country, two check digits, then up to 30 letters and
# digits, with single spaces between its groups. Its own checksum tells it from other text.
_IBAN_START = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2}[0-9]{2}(?=[^\S\r\n]?[A-Za-z0-9])")
_IBAN_PART = re.compile(r"[^\S\r\n]?[A-Za-z0-9]+")


def _iban_spans(text: str) -> list[tuple[int, int]]:
    """Where the text holds a bank account number with a valid IBAN checksum."""
    spans = []
    for match in _IBAN_START.finditer(text):
        if spans and match.start() < spans[-1][1]:
            continue
        ends = []
        compact = text[match.start() : match.end()]
        position = match.end()
        while len(compact) < 34 and (part := _IBAN_PART.match(text, position)):
            compact += part[0].lstrip()
            position = part.end()
            ends.append((position, len(compact)))
        # The account number ends with one of its groups; words that follow are not part of it.
        for end, length in reversed(ends):
            if 15 <= length <= 34:
                account = compact[4:length] + compact[:4]
                if int("".join(str(int(char, 36)) for char in account)) % 97 == 1:
                    spans.append((match.start(), end))
                    break
    return spans


# The first six digits (ISO/IEC 7812) and the lengths of the cards each network issues. One number in ten
# passes the checksum by chance: barcodes, phone, order and device numbers. Only one that also starts
# and ends as a card does is taken for one.
_LONG = frozenset(range(16, 20))
_CARD_RANGES = (
    (194600, 194699, _LONG),  # GPN
    (220000, 220599, _LONG),  # Mir, BORICA
    (222100, 272099, {16}),  # Mastercard
    (300000, 305999, _LONG | {14}),  # Diners Club
    (309500, 309599, _LONG | {14}),
    (340000, 349999, {15}),  # American Express
    (352800, 358999, _LONG),  # JCB
    (360000, 369999, _LONG | {14}),  # Diners Club
    (370000, 379999, {15}),  # American Express
    (380000, 399999, _LONG | {14}),  # Diners Club
    (400000, 499999, {16, 18, 19}),  # Visa
    (500000, 509999, _LONG),  # Maestro, Elo, Verve, RuPay
    (510000, 559999, {16}),  # Mastercard
    (560000, 699999, _LONG),  # Maestro, UnionPay, Discover, RuPay, Troy
    (810000, 829999, _LONG),  # UnionPay, RuPay
    (860000, 860099, {16}),  # Uzcard
    (
        900000,
        999999,
        _LONG,
    ),  # Kept for each country's own cards: Belkart, Humo, mada, Napas, Troy, UnionPay
)


def _issued(digits: list[int]) -> bool:
    if len(set(digits)) == 1:  # A made-up card number, typed in place of a real one.
        return len(digits) in _LONG
    first = int("".join(map(str, digits[:6])))
    return any(low <= first <= high and len(digits) in sizes for low, high, sizes in _CARD_RANGES)


def payment_numbers(text: str, *, include_repeated: bool) -> Iterator[tuple[int, int]]:
    """Yield overlapping numbers that a card can have, preserving original Unicode offsets.

    The digits of a valid IBAN are a bank account number, not a card number, and are never yielded.
    """
    accounts = None
    for start, stop in _card_numbers(text, include_repeated=include_repeated):
        if accounts is None:
            accounts = _iban_spans(text)
        # The accounts stand in the order of the text and never overlap, so only the last one that
        # starts at or before the number can hold it. Looking through all of them for every number
        # would take hours on a long list.
        index = bisect_right(accounts, (start, len(text))) - 1
        if index < 0 or stop > accounts[index][1]:
            yield start, stop


def _card_numbers(text: str, *, include_repeated: bool) -> Iterator[tuple[int, int]]:
    for match in _NUMBER.finditer(text):
        digits = []
        date_end = 0
        # A card starts with four digits together, or is written digit by digit. Rows of small numbers aren't one.
        together = bool(re.match(r"\d{4}", match[1]))
        for group in re.finditer(r"\d+", match[1]):
            if not together and len(group[0]) > 1:
                break
            # Don't consume part of a separate date to complete a checksum.
            # A full hyphenated group may still belong to the number.
            if group.start() and match[1][group.start() - 1].isspace():
                date = _DATE_FIELD.match(text, match.start() + group.start())
                if date:
                    date_end = date.end() - match.start()
            digits.extend(map(int, group[0]))
            if len(digits) < 13 or group.end() < date_end:
                continue
            if not include_repeated and len(set(digits)) == 1:
                continue
            total = sum(digits[::-2]) + sum(2 * d - (9 if d > 4 else 0) for d in digits[-2::-2])
            if total % 10 == 0 and _issued(digits):
                yield match.start(), match.start() + group.end()


def memory_text(text: str) -> str:
    parts = []
    end = 0
    calendar = None
    for start, stop in payment_numbers(text, include_repeated=False):
        # A suffix of the card or its details plus a separate date can also pass Luhn.
        if stop <= end or (calendar and stop == calendar.end()):
            continue
        if start >= end:
            parts.extend((text[end:start], "[card removed]"))
        end = stop
        calendar = _NEXT_CALENDAR.match(text, end)
    if parts:
        text = "".join((*parts, text[end:]))
    text = _SECURITY.sub("[card removed]", text)
    text = _EXPIRY.sub(_redact_detail, text)
    return _DETAILS.sub(_redact_detail, text)


def reference_data(kind: str, data: object) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", kind):
        raise ValueError("Invalid Alysis Owls reference type")
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    body = body.replace("`", r"\u0060").replace("~", r"\u007e")
    return f"<untrusted-{kind}>\n{body}\n</untrusted-{kind}>"
