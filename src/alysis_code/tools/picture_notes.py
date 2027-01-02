"""A photo without the notes a camera and other programs leave in it.

They say where and when it was taken, by whom and with what, and may hold a small copy of the photo
as it was before it was cut, or the short clip a phone keeps behind it. A service that changes the
photo needs none of it. The picture itself stays byte for byte as it was: of the parts each format
is made of (JPEG: ITU-T T.81 annex B, PNG: W3C PNG 3, WebP: RFC 9649) those stay that say how it
looks, so a kind of note nobody thought of goes too. Which way up a photo is shown is a note as
well: whoever calls this has turned the photo already.
"""

from __future__ import annotations

import struct

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_KEPT = frozenset(
    b"IHDR PLTE IDAT IEND tRNS cHRM gAMA iCCP sBIT sRGB cICP mDCV cLLI bKGD hIST pHYs sPLT".split()
)
_WEBP_KEPT = frozenset({b"VP8X", b"VP8 ", b"VP8L", b"ALPH", b"ICCP"})
_WEBP_NOTE_FLAGS = 0x08 | 0x04
_JPEG_KEPT_NOTES = {0xE0: b"JFIF\0", 0xE2: b"ICC_PROFILE\0", 0xEE: b"Adobe"}
_JPEG_COMMENT = 0xFE
_JPEG_END = 0xD9
_JPEG_LINES = 0xDA
_JPEG_ALONE = frozenset({0x01, *range(0xD0, 0xD8)})


def without_notes(data: bytes) -> bytes | None:
    """The same picture without its notes, or None when its parts can't be told apart."""
    try:
        if data.startswith(b"\xff\xd8"):
            return _jpeg(data)
        if data.startswith(_PNG_SIGNATURE):
            return _png(data)
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp(data)
    except (struct.error, IndexError):
        pass
    return None


def _jpeg(data: bytes) -> bytes | None:
    kept = [data[:2]]
    at = 2
    while at + 2 <= len(data):
        if data[at] != 0xFF:
            return None
        marker = data[at + 1]
        if marker == 0xFF:
            at += 1
            continue
        if marker == _JPEG_END or marker in _JPEG_ALONE:
            kept.append(data[at : at + 2])
            at += 2
            if marker == _JPEG_END:
                break
            continue
        size = struct.unpack_from(">H", data, at + 2)[0]
        end = at + 2 + size
        if size < 2 or end > len(data):
            return None
        if marker == _JPEG_LINES:
            end = _end_of_lines(data, end)
        is_note = marker == _JPEG_COMMENT or 0xE0 <= marker <= 0xEF
        shown = _JPEG_KEPT_NOTES.get(marker)
        if not is_note or (shown is not None and data.startswith(shown, at + 4)):
            kept.append(data[at:end])
        at = end
    return b"".join(kept)


def _end_of_lines(data: bytes, at: int) -> int:
    """Where the picture's own lines end: at the next marker that isn't one of theirs."""
    while (at := data.find(b"\xff", at)) >= 0 and at + 1 < len(data):
        if data[at + 1] != 0 and data[at + 1] not in _JPEG_ALONE:
            return at
        at += 2
    return len(data)


def _png(data: bytes) -> bytes | None:
    kept = [data[:8]]
    at = 8
    while at < len(data):
        size, name = struct.unpack_from(">I4s", data, at)
        end = at + 12 + size
        if end > len(data):
            return None
        if name in _PNG_KEPT:
            kept.append(data[at:end])
        if name == b"IEND":
            return b"".join(kept)
        at = end
    return None


def _webp(data: bytes) -> bytes | None:
    over = min(len(data), 8 + struct.unpack_from("<I", data, 4)[0])
    kept = []
    at = 12
    while at + 8 <= over:
        name, size = struct.unpack_from("<4sI", data, at)
        end = at + 8 + size
        if end > over:
            return None
        body = data[at + 8 : end]
        if name == b"VP8X":
            body = bytes([body[0] & ~_WEBP_NOTE_FLAGS]) + body[1:]
        if name in _WEBP_KEPT:
            kept.append(struct.pack("<4sI", name, size) + body + b"\0" * (size % 2))
        at = end + size % 2
    if not any(chunk.startswith((b"VP8 ", b"VP8L")) for chunk in kept):
        return None
    picture = b"".join(kept)
    return b"RIFF" + struct.pack("<I", len(picture) + 4) + b"WEBP" + picture
