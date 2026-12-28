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


# A formula in a worksheet, with or without a namespace prefix.
_FORMULA = re.compile(rb"<(?:[\w.-]{1,40}:)?f[\s/>]")
_ENTITIES = re.compile(rb"<!(?:DOCTYPE|ENTITY)", re.IGNORECASE)


def _holds(package: zipfile.ZipFile, entry: zipfile.ZipInfo, wanted: re.Pattern[bytes]) -> bool:
    """Whether a part holds the pattern, looked at a piece at a time, however long it is."""
    with package.open(entry) as stream:
        before = b""
        while piece := stream.read(1024 * 1024):
            if wanted.search(before + piece):
                return True
            before = (before + piece)[-64:]
    return False


def declares_entities(package: zipfile.ZipFile, entry: zipfile.ZipInfo) -> bool:
    """Whether an XML part declares entities, which the ordinary Office files never do."""
    return _holds(package, entry, _ENTITIES)


def has_formulas(data: bytes) -> bool:
    """Whether any worksheet of a workbook has a formula."""
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return any(
            _holds(package, entry, _FORMULA)
            for entry in package.infolist()
            if entry.filename.endswith(".xml") and "worksheets/" in entry.filename
        )
