"""Read and write a text file without changing the encoding it already has.

Only what the bytes state themselves is used: a byte order mark, or valid UTF-8. Text in any
other encoding cannot be named reliably from its bytes, so its undecodable bytes are carried
through unchanged and written back exactly as they were.
"""

from __future__ import annotations

import codecs
import locale
import re
import unicodedata
from collections.abc import Iterator, Mapping
from itertools import islice

UTF8 = "utf-8"
UNKNOWN_ENCODING = "unknown"
_NOT_FOR_FILES = frozenset(
    {
        "idna",
        "punycode",
        "undefined",
        "unicode_escape",
        "raw_unicode_escape",
        "unicode-escape",
        "raw-unicode-escape",
        "mbcs",
        "oem",
    }
)

_MARKED = (
    (codecs.BOM_UTF8, "utf-8-marked", UTF8),
    (codecs.BOM_UTF16_LE, "utf-16-le-marked", "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be-marked", "utf-16-be"),
)


# Neither marked nor UTF-8, a file doesn't say which code page wrote it. Its own words, read in
# each of the usual ones, do.
_OLDER_ENCODINGS = {
    "windows-1252": "Western European",
    "windows-1250": "Central European",
    "windows-1251": "Cyrillic",
    "windows-1253": "Greek",
    "shift_jis": "Japanese",
    "gb18030": "Chinese",
}
_SAMPLE_WORDS, _SAMPLE_CHARS = 4, 24
# So many words with a character outside ASCII tell what all of them would.
_WORDS_LOOKED_AT = 2_000


def other_encoding_hint(data: bytes, encodings: Mapping[str, str] = _OLDER_ENCODINGS) -> str:
    """Which encoding to name for data that is neither marked nor UTF-8. It may end early.

    ``encodings`` are those to try, each with the languages it is for."""
    readings: dict[str, list[str]] = {}
    for name, used_for in encodings.items():
        try:
            text = codecs.getincrementaldecoder(name)().decode(data)
        except UnicodeDecodeError:
            continue
        if words := _telling_words(text):
            readings.setdefault(words, []).append(f"{name} ({used_for})")
    if not readings:
        return "encoding set to the one its language usually has"
    choices = "; ".join(f"{' or '.join(names)}: {words}" for words, names in readings.items())
    return (
        "encoding set to the one in which its words make sense, or to another that their language "
        f"uses. They read as {choices}"
    )


def usual_encoding(data: bytes) -> str | None:
    """The encoding older programs on this computer save in, if ``data`` reads well in it.

    Windows has one for each region. ``data`` is neither marked nor UTF-8 and may end early."""
    codec = text_codec(locale.getencoding())
    if codec in {None, "ascii", UTF8}:
        return None
    return codec if reads_well(data, codec) else None


def reads_well(data: bytes, codec: str) -> bool:
    """Whether ``data``, which may end early, is text of ``codec`` as far as its words show."""
    try:
        text = codecs.getincrementaldecoder(codec)().decode(data)
    except UnicodeDecodeError:
        return False
    return _reads_well(text)


def _reads_well(text: str) -> bool:
    """Whether no word shows the marks of an encoding from another region.

    Those are Latin and Greek or Cyrillic letters in one word, a sign such as "\u00b3" between two
    letters, and Latin words made mostly of characters outside ASCII."""
    latin = outside_ascii = 0
    for word in _words_outside_ascii(r"[^\s\x00-\x2f:-@]+", text):
        if any(
            before.isalpha() and after.isalpha() and _is_sign(sign)
            for before, sign, after in zip(word, word[1:], word[2:], strict=False)
        ):
            return False
        scripts = [unicodedata.name(char, "").partition(" ")[0] for char in word if char.isalpha()]
        if len({"LATIN", "GREEK", "CYRILLIC"} & set(scripts)) > 1:
            return False
        if "LATIN" in scripts:
            latin += len(word)
            outside_ascii += sum(char > "\x7f" for char in word)
    return outside_ascii * 2 <= latin


def _words_outside_ascii(word: str, text: str) -> Iterator[str]:
    found = (match[0] for match in re.finditer(word, text) if not match[0].isascii())
    return islice(found, _WORDS_LOOKED_AT)


def _is_sign(char: str) -> bool:
    kind = unicodedata.category(char)
    # An acute accent often stands for an apostrophe.
    return (
        char in "\u00a1\u00bf" or (kind in {"No", "Cc"} or kind[0] == "S") and char not in "\u00b4`"
    )


def _telling_words(text: str) -> str:
    """Words that each show a character outside ASCII that the ones before them don't."""
    words: list[str] = []
    seen: set[str] = set()
    for found in _words_outside_ascii(r"[^\s,;|<>]+", text):
        word = found.strip("\"'")[:_SAMPLE_CHARS]
        new = {char for char in word if char > "\x7f"} - seen
        if new:
            words.append(repr(word))
            seen |= new
        if len(words) == _SAMPLE_WORDS:
            break
    return ", ".join(words)


def text_codec(name: object) -> str | None:
    """The codec of a text encoding a person or a program may name, or None.

    Python also lists conversions between texts, and codecs that read escapes or parts of host
    names; no file is written in those."""
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        info = codecs.lookup(name.strip())
    except (LookupError, ValueError):
        return None
    if not getattr(info, "_is_text_encoding", True) or info.name in _NOT_FOR_FILES:
        return None
    return info.name


def decode_text_file(data: bytes, *, read_as: str | None = None) -> tuple[str, str]:
    """Return the text without its byte order mark, and the name to encode it back with.

    ``read_as`` is the encoding the reader found its words to make sense in. It counts for bytes
    that don't state another themselves, and only when it gives back exactly these bytes."""
    for mark, name, codec in _MARKED:
        if data.startswith(mark):
            try:
                return data[len(mark) :].decode(codec), name
            except UnicodeDecodeError:
                break
    try:
        return data.decode(UTF8), UTF8
    except UnicodeDecodeError:
        pass
    if codec := text_codec(read_as):
        try:
            text = data.decode(codec)
            if text.encode(codec) == data:
                return text, codec
        except UnicodeError:
            pass
    return data.decode(UTF8, errors="surrogateescape"), UNKNOWN_ENCODING


def characters_without_a_place(text: str, encoding: str) -> str:
    """The characters of ``text`` that an older encoding doesn't have, each once."""
    if encoding in {UTF8, UNKNOWN_ENCODING, *(name for _mark, name, _codec in _MARKED)}:
        return ""
    missing = []
    for char in dict.fromkeys(text):
        try:
            char.encode(encoding)
        except UnicodeEncodeError:
            missing.append(char)
    return "".join(missing)


def encode_text_file(text: str, encoding: str) -> bytes:
    """The exact file bytes for ``text`` in an encoding named by :func:`decode_text_file`."""
    if encoding == UNKNOWN_ENCODING:
        return text.encode(UTF8, errors="surrogateescape")
    for mark, name, codec in _MARKED:
        if encoding == name:
            return mark + text.encode(codec)
    return text.encode(encoding)
