"""Data boundaries for Alysis Owls memory and routine runs."""

import json
import re
from collections.abc import Iterator

# Look ahead from every digit group: a preceding number can pass the checksum
# with only part of the next one. Never take a slice of a longer digit run.
_NUMBER = re.compile(r"(?<!\d)(?=(\d(?:(?:[^\S\r\n]+|-)?\d){12,18})(?!\d))")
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


def payment_numbers(text: str, *, include_repeated: bool) -> Iterator[tuple[int, int]]:
    """Yield overlapping checksum-valid numbers, preserving original Unicode offsets."""
    for match in _NUMBER.finditer(text):
        digits = []
        date_end = 0
        for group in re.finditer(r"\d+", match[1]):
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
            if total % 10 == 0:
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
