"""Office's "Strict Open XML" saves, read as the ordinary files they otherwise equal.

Excel and Word offer the ISO strict variant under the same extensions. Its parts are the usual
ones under other namespaces, which the format libraries don't know: they find an empty workbook
or no document at all.
"""

import io
import re
import zipfile

_STRICT = b"http://purl.oclc.org/ooxml/"
_NAMESPACE = re.compile(re.escape(_STRICT) + rb"(\w+)/")


def is_strict(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            return _STRICT in package.read("_rels/.rels")
    except (zipfile.BadZipFile, KeyError, RuntimeError, NotImplementedError, EOFError):
        return False


def transitional(data: bytes) -> bytes:
    """The same package with the ordinary namespaces; any other file is returned unchanged."""
    if not is_strict(data):
        return data
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as package,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as ordinary,
    ):
        for entry in package.infolist():
            part = package.read(entry)
            if entry.filename.endswith((".xml", ".rels")):
                part = _NAMESPACE.sub(rb"http://schemas.openxmlformats.org/\1/2006/", part)
            ordinary.writestr(entry.filename, part)
    return out.getvalue()
