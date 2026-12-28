"""Office files with macros: what the engine shows of them, and to which program.

The edit keeps every byte of the macros. A converter gets the file without them, so none can run.
"""

from __future__ import annotations

import io
import re
import zipfile

_MACRO_PART = re.compile(r"(?:.*/)?(?:vbaProject[^/]*|vbaData\.xml)", re.IGNORECASE)
_RELATION = re.compile(rb"<(?:[\w.-]+:)?Relationship\b[^>]*?(?:/>|></(?:[\w.-]+:)?Relationship>)")
# The main part says that the file has macros, and Office opens no file whose name says otherwise.
_WITH_MACROS = {
    b"application/vnd.ms-word.document.macroEnabled.main+xml": (
        b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    ),
    b"application/vnd.ms-excel.sheet.macroEnabled.main+xml": (
        b"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
    ),
    b"application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml": (
        b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
    ),
}


def has_macros(names) -> bool:
    return any(_MACRO_PART.fullmatch(name) for name in names)


def without_macros(data: bytes) -> bytes:
    """The same document with no macro in it, or the same bytes if there was none."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if not has_macros(archive.namelist()):
            return data
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as plain:
            for entry in archive.infolist():
                if _MACRO_PART.match(entry.filename):
                    continue
                part = archive.read(entry)
                if entry.filename == "[Content_Types].xml":
                    for macro, ordinary in _WITH_MACROS.items():
                        part = part.replace(macro, ordinary)
                elif entry.filename.endswith(".rels"):
                    part = _RELATION.sub(
                        lambda found: b"" if b"vbaProject" in found[0] else found[0], part
                    )
                plain.writestr(entry, part)
    return stream.getvalue()
