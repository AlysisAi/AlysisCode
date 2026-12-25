"""Read and write a text file without changing the encoding it already has.

Only what the bytes state themselves is used: a byte order mark, or valid UTF-8. Text in any
other encoding cannot be named reliably from its bytes, so its undecodable bytes are carried
through unchanged and written back exactly as they were.
"""

from __future__ import annotations

import codecs

UTF8 = "utf-8"
UNKNOWN_ENCODING = "unknown"

_MARKED = (
    (codecs.BOM_UTF8, "utf-8-marked", UTF8),
    (codecs.BOM_UTF16_LE, "utf-16-le-marked", "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be-marked", "utf-16-be"),
)


def decode_text_file(data: bytes) -> tuple[str, str]:
    """Return the text without its byte order mark, and the name to encode it back with."""
    for mark, name, codec in _MARKED:
        if data.startswith(mark):
            try:
                return data[len(mark) :].decode(codec), name
            except UnicodeDecodeError:
                break
    try:
        return data.decode(UTF8), UTF8
    except UnicodeDecodeError:
        return data.decode(UTF8, errors="surrogateescape"), UNKNOWN_ENCODING


def encode_text_file(text: str, encoding: str) -> bytes:
    """The exact file bytes for ``text`` in an encoding named by :func:`decode_text_file`."""
    if encoding == UNKNOWN_ENCODING:
        return text.encode(UTF8, errors="surrogateescape")
    for mark, name, codec in _MARKED:
        if encoding == name:
            return mark + text.encode(codec)
    return text.encode(encoding)
