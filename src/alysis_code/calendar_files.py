"""Calendar (.ics) and contact (.vcf) files as the programs that open them want them.

What the format asks for and the writer can't be expected to think of is added: line ends, folded
long lines, an event's id and time stamp. What only the writer can put right is refused by name.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from uuid import uuid4

_PROPERTY = re.compile(
    r'(?P<name>(?:[A-Za-z0-9-]+\.)?[A-Za-z0-9-]+)(?P<settings>(?:;[^":;]*(?:"[^"]*"[^":;]*)*)*)'
    r":(?P<value>.*)"
)
_MOMENT = re.compile(r"\d{8}(?:T\d{6}Z?)?")
_LINE_BYTES = 75
_ENTRIES = frozenset({"VEVENT", "VTODO", "VJOURNAL"})
_MOMENTS = frozenset({"DTSTART", "DTEND", "DUE", "RECURRENCE-ID", "EXDATE"})
_WORDS = frozenset({"SUMMARY", "DESCRIPTION", "LOCATION", "COMMENT"})


def unfolded(text: str) -> list[str]:
    """The lines as written, each property on one line."""
    text = re.sub(r"\r\n?", "\n", text)
    return [line for line in re.sub(r"\n[ \t]", "", text).split("\n") if line.strip()]


def _folded(line: str) -> str:
    """A line of more than 75 bytes goes on in the next one, after a space."""
    parts, part, size = [], "", 0
    for char in line:
        length = len(char.encode("utf-8"))
        if size + length > _LINE_BYTES:
            parts.append(part)
            part, size = " ", 1
        part += char
        size += length
    return "\r\n".join([*parts, part])


def _moments(value: str) -> list[datetime] | None:
    found = []
    for moment in value.split(","):
        if not _MOMENT.fullmatch(moment):
            return None
        try:
            found.append(datetime.fromisoformat(moment.removesuffix("Z")))
        except ValueError:
            return None
    return found


class _Block:
    def __init__(self, name: str) -> None:
        self.name = name
        self.lines: list[str] = []
        self.values: dict[str, tuple[str, str]] = {}

    def add_first(self, *lines: str) -> None:
        self.lines[1:1] = lines


def _close_event(event: _Block) -> None:
    if "DTSTART" not in event.values:
        raise ValueError("An event has no DTSTART. Give each event its start.")
    start, end = event.values["DTSTART"], event.values.get("DTEND")
    # Two time zones, or a time in one and a time in UTC, can't be compared as they stand.
    if end is None or start[0] != end[0] or start[1].endswith("Z") != end[1].endswith("Z"):
        return
    begins, ends = _moments(start[1]), _moments(end[1])
    if "T" not in start[1] and "T" not in end[1] and begins == ends:
        raise ValueError(
            f"The event on {start[1]} ends on the day it starts. For whole days DTEND is the day "
            "after the last one, or is left out for a single day."
        )
    if ends < begins:
        raise ValueError(f"The event that starts at {start[1]} ends before that, at {end[1]}.")


def _close(block: _Block) -> None:
    now = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    missing = {
        **(
            {"VERSION": "2.0", "PRODID": "-//Alysis//Owls//EN"} if block.name == "VCALENDAR" else {}
        ),
        **({"UID": str(uuid4()), "DTSTAMP": now} if block.name in _ENTRIES else {}),
        **({"VERSION": "3.0"} if block.name == "VCARD" else {}),
    }
    added = [f"{name}:{value}" for name, value in missing.items() if name not in block.values]
    if block.name == "VEVENT":
        _close_event(block)
    if block.name == "VCARD":
        if "FN" not in block.values:
            raise ValueError("A contact has no FN, the name to show. Give each one its FN.")
        if "N" not in block.values and block.values.get("VERSION", ("", "3.0"))[1] == "3.0":
            added.append(f"N:{block.values['FN'][1]};;;;")
    block.add_first(*added)


def _tidied(line: str, number: int, block: _Block) -> str:
    found = _PROPERTY.fullmatch(line)
    if found is None:
        raise ValueError(
            f"Line {number} ({line[:60]!r}) isn't a NAME:value line. Write a line break inside a "
            "text as \\n."
        )
    name, settings, value = (
        found["name"].upper().rpartition(".")[2],
        found["settings"],
        found["value"],
    )
    if block.name in _ENTRIES:
        if name in _MOMENTS:
            value = value.strip()
            if _moments(value) is None:
                raise ValueError(
                    f"{line[:80]!r} isn't a date that exists. Write a day as 20270131 and a time "
                    "as 20270131T143000."
                )
            if "T" not in value and "VALUE=" not in settings.upper():
                settings += ";VALUE=DATE"
        elif name in _WORDS:
            value = re.sub(r"(?<!\\)([,;])", r"\\\1", value)
    block.values.setdefault(name, (settings, value))
    return f"{found['name'].upper()}{settings}:{value}"


def ready_to_open(text: str, outermost: str) -> str:
    """The file for ``text``, whose blocks are all of the kind ``outermost``."""
    done: list[str] = []
    open_blocks: list[_Block] = []
    entries = 0
    ids: set[tuple[str, str]] = set()
    for number, line in enumerate(unfolded(text), 1):
        kind, _, name = (part.strip().upper() for part in line.partition(":"))
        if kind == "BEGIN":
            if not open_blocks and name != outermost:
                break
            entries += name in _ENTRIES or name == "VCARD"
            open_blocks.append(_Block(name))
            open_blocks[-1].lines.append(f"BEGIN:{name}")
        elif not open_blocks:
            break
        elif kind == "END":
            block = open_blocks.pop()
            if name != block.name:
                raise ValueError(f"Line {number} ends {name}, but {block.name} is still open.")
            _close(block)
            uid = block.values.get("UID")
            if block.name in _ENTRIES and uid and "RECURRENCE-ID" not in block.values:
                # Of two events with one id a calendar keeps only the last.
                if uid in ids:
                    at = block.lines.index(f"UID{uid[0]}:{uid[1]}")
                    block.lines[at] = f"UID:{uuid4()}"
                ids.add(uid)
            block.lines.append(f"END:{name}")
            (open_blocks[-1].lines if open_blocks else done).extend(block.lines)
        else:
            open_blocks[-1].lines.append(_tidied(line, number, open_blocks[-1]))
    else:
        if open_blocks:
            raise ValueError(f"END:{open_blocks[-1].name} is missing.")
        if entries:
            return "".join(f"{_folded(line)}\r\n" for line in done)
        raise ValueError("The file has no entry in it.")
    raise ValueError(f"Everything in this file stands between BEGIN:{outermost} and its END.")
