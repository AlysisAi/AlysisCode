"""Names in a PDF keep their bytes.

A name may be in any encoding, as many Chinese fonts have it. pypdf guesses the encoding and writes
the name anew as UTF-8. That is another name to a viewer, which then takes another font for the text
or finds none. So a name that isn't UTF-8 is carried along byte for byte.
"""

from __future__ import annotations

import codecs

from pypdf.generic import NameObject

_ENCODING = "alysis-pdf-name"
_AS_IT_IS = {byte for byte in range(33, 127) if byte not in b"#()<>[]{}/%"}


def _decode(data, errors="strict"):
    return bytes(data).decode("utf-8", "surrogateescape"), len(data)


def _encode(text, errors="strict"):
    return text.encode("utf-8", "surrogateescape"), len(text)


def _find(name: str):
    if name.replace("_", "-") == _ENCODING:
        return codecs.CodecInfo(_encode, _decode, name=_ENCODING)
    return None


def _written(self: NameObject) -> bytes:
    data = self.removeprefix("/").encode("utf-8", "surrogateescape")
    return b"/" + b"".join(bytes([b]) if b in _AS_IT_IS else b"#%02X" % b for b in data)


def keep_bytes() -> None:
    codecs.register(_find)
    NameObject.CHARSETS = (_ENCODING,)
    NameObject.renumber = _written
