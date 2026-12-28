"""Saved emails: .eml, as most mail programs save them, and Outlook's own .msg."""

from __future__ import annotations

import re
import struct
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from ...bots.documents import cell_text, clean
from . import Contents
from .markup import markup_text

_HEADERS = ("From", "To", "Cc", "Bcc", "Date", "Subject")
_FIRST_LINE = re.compile(rb"\s*(?:From [^\n]*\n)?([A-Za-z][A-Za-z0-9-]*):[ \t]")
_OF_MAIL = re.compile(
    rb"^(from|to|cc|date|subject|received|return-path|message-id|mime-version|delivered-to):",
    re.I | re.M,
)


def is_mail(data: bytes) -> bool:
    head = re.split(rb"\r?\n\r?\n", data[:65536], maxsplit=1)[0]
    return (
        bool(_FIRST_LINE.match(head)) and len({m[1].lower() for m in _OF_MAIL.finditer(head)}) >= 3
    )


def _named(members: dict[str, Callable[[], bytes]], name: str) -> str:
    """The attachment's name, told apart from another one with the same name."""
    plain = cell_text(name) or "attachment"
    path, number, free = PurePosixPath(plain), 2, plain
    while free in members:
        free, number = f"{path.stem} ({number}){path.suffix}", number + 1
    return free


def _text(headers: list[tuple[str, str]], body: str, names: list[str]) -> str:
    lines = [f"{title}: {value}\n" for title, value in headers if value]
    listed = (
        f"\n--- Attached files ---\n{''.join(f'{name}{chr(10)}' for name in names)}"
        if names
        else ""
    )
    return f"{''.join(lines)}\n{clean(body).strip()}\n{listed}"


def mail_contents(data: bytes) -> Contents:
    from email import message_from_bytes, policy

    message = message_from_bytes(data, policy=policy.default)
    members: dict[str, Callable[[], bytes]] = {}
    body = message.get_body(("plain", "html"))
    for part in message.walk():
        if part is body or part.is_multipart() and part.get_content_type() != "message/rfc822":
            continue
        if part.get_content_type() == "message/rfc822":
            inner = part.get_content()
            name = _named(members, part.get_filename() or f"{inner.get('Subject') or 'email'}.eml")
            members[name] = inner.as_bytes
        elif part.get_filename() or part.get_content_maintype() not in ("text", "multipart"):
            name = part.get_filename() or f"attachment.{part.get_content_subtype()}"
            members[_named(members, name)] = lambda part=part: part.get_payload(decode=True) or b""
    words = ""
    if body is not None:
        words = body.get_content()
        if body.get_content_subtype() == "html":
            words = markup_text(words)
    headers = [(name, cell_text(message.get(name))) for name in _HEADERS]
    return Contents("email", _text(headers, words, list(members)), members)


# ---------------------------------------------------------------- Outlook


def outlook_contents(file) -> Contents:
    members: dict[str, Callable[[], bytes]] = {}
    return Contents("Outlook email", _outlook_text(file, [], members), members)


def _outlook_text(file, place: list[str], members: dict[str, Callable[[], bytes]]) -> str:
    fixed = file.openstream([*place, "__properties_version1.0"]).read()
    codec = _codec(_fixed(fixed, place, 0x3FFD) or _fixed(fixed, place, 0x3FDE))

    def value(number: int, at: list[str] = place) -> str:
        for kind, encoding in (("001F", "utf-16-le"), ("001E", codec)):
            stream = [*at, f"__substg1.0_{number:04X}{kind}"]
            if file.exists(stream):
                return file.openstream(stream).read().decode(encoding, "replace").rstrip("\0")
        return ""

    sender, address = value(0x0C1A), value(0x5D01) or value(0x0C1F)
    moment = _fixed(fixed, place, 0x0039) or _fixed(fixed, place, 0x0E06)
    headers = [
        ("From", f"{sender} <{address}>" if "@" in address and address != sender else sender),
        ("To", value(0x0E04)),
        ("Cc", value(0x0E03)),
        ("Date", _moment(moment)),
        ("Subject", value(0x0037)),
    ]
    body = value(0x1000)
    html = [*place, "__substg1.0_10130102"]
    if not body.strip() and file.exists(html):
        page = _codec(_fixed(fixed, place, 0x3FDE))
        body = markup_text(file.openstream(html).read().decode(page, "replace"))
    names, inner = [], []
    folders = {
        entry[len(place)]
        for entry in file.listdir()
        if entry[: len(place)] == place
        and len(entry) > len(place) + 1
        and entry[len(place)].startswith("__attach_version1.0_")
    }
    for folder in sorted(folders):
        at = [*place, folder]
        name = value(0x3707, at) or value(0x3704, at) or value(0x3001, at)
        data, message = [*at, "__substg1.0_37010102"], [*at, "__substg1.0_3701000D"]
        if file.exists([*message, "__properties_version1.0"]):
            inner.append(f"\n--- Attached email ---\n{_outlook_text(file, message, members)}")
        elif file.exists(data):
            name = _named(members, name)
            content = file.openstream(data).read()
            members[name] = lambda content=content: content
            names.append(name)
    return _text(headers, body, names) + "".join(inner)


def _fixed(properties: bytes, place: list[str], number: int) -> int:
    """One of the values the message keeps in a list instead of in a file of its own."""
    for at in range(24 if place else 32, len(properties) - 15, 16):
        kind, found, _flags, value = struct.unpack_from("<HHIQ", properties, at)
        if found == number:
            return value if kind == 0x0040 else value & 0xFFFFFFFF
    return 0


def _codec(page: int) -> str:
    import codecs

    name = {0: "cp1252", 65001: "utf-8", 1200: "utf-16-le"}.get(page, f"cp{page}")
    name = f"iso8859-{page - 28590}" if 28591 <= page <= 28605 else name
    try:
        return codecs.lookup(name).name
    except LookupError:
        return "cp1252"


def _moment(filetime: int) -> str:
    if not filetime:
        return ""
    moment = datetime(1601, 1, 1, tzinfo=UTC) + timedelta(microseconds=filetime // 10)
    return moment.strftime("%Y-%m-%d %H:%M UTC")
