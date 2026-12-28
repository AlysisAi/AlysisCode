"""The names of the files in a ZIP archive, in the letters they were packed with.

A name outside ASCII should carry the mark that it is UTF-8. Many programs leave the mark out: the
ones that come with Linux and macOS store UTF-8 all the same, and Windows stores the names in the
older encoding of its region. Python reads all of them as those of an old American PC.
"""

from __future__ import annotations

import sys
import zipfile
from dataclasses import dataclass, field

from ...text_file_encoding import other_encoding_hint, reads_well

_UTF8_MARK = 0x800
_PYTHONS_GUESS = "cp437"
#: What the consoles and the archives of Windows use, one for each region.
_CONSOLE_ENCODINGS = {
    "cp850": "Western European",
    "cp852": "Central European",
    "cp866": "Cyrillic",
    "cp737": "Greek",
    "shift_jis": "Japanese",
    "gb18030": "Chinese",
}
_HINT_BYTES = 65_536


@dataclass
class ZipNames:
    """The name of each entry, by its place in the archive."""

    names: list[str]
    #: Another reading of a name, and the name listed for it.
    others: dict[str, str] = field(default_factory=dict)
    note: str | None = None


def computer_encoding() -> str | None:
    """The older encoding in which this computer packs the names of files, where it has one."""
    return "oem" if sys.platform == "win32" else None


def _read(names: list[bytes], encoding: str) -> list[str] | None:
    try:
        return [name.decode(encoding) for name in names]
    except (UnicodeDecodeError, LookupError):
        return None


def zip_names(entries: list[zipfile.ZipInfo], given: str | None = None) -> ZipNames:
    """``given`` is the encoding to read the names in that are neither marked nor UTF-8."""
    result = ZipNames([entry.filename for entry in entries])
    unmarked = [
        number
        for number, entry in enumerate(entries)
        if not entry.flag_bits & _UTF8_MARK
        and not entry.orig_filename.isascii()
        # Otherwise the entry gives its name a second time, in UTF-8, and Python took that one.
        and entry.filename == entry.orig_filename
    ]
    if not unmarked:
        return result
    raw = [entries[number].orig_filename.encode(_PYTHONS_GUESS) for number in unmarked]
    read = _read(raw, "utf-8")
    if read is not None:
        result.note = (
            "Names in this archive lack the mark that they are UTF-8, so Windows may show them "
            "garbled. This matters only if the archive was packed now, for someone else: pack it "
            "again with Python's zipfile or shutil.make_archive, which set the mark."
        )
    else:
        sample = b"\n".join(raw)[:_HINT_BYTES]
        hint = other_encoding_hint(sample, _CONSOLE_ENCODINGS)
        if given:
            read = [name.decode(given, "replace") for name in raw]
            said = f"read as {given}. If they make no sense, that is not their encoding."
        elif (own := computer_encoding()) and reads_well(sample, own) and (read := _read(raw, own)):
            said = (
                "read in the one this computer uses. If they make no sense, read the archive "
                f"again with {hint}."
            )
        else:
            said = f"garbled here. Never guess them: read the archive again with {hint}."
        result.note = f"Names in this archive are in an older encoding. They are {said}"
    readings = [_read(raw, name) for name in _CONSOLE_ENCODINGS]
    unclear = set()
    for place, number in enumerate(unmarked):
        guess = result.names[number]
        name = result.names[number] = read[place] if read else guess
        for other in (guess, *(names[place] for names in readings if names)):
            if result.others.setdefault(other, name) != name:
                unclear.add(other)
    for other in unclear:
        del result.others[other]
    return result
