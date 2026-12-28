"""The text of any file a person hands over, and the files and pictures inside it.

What a file is comes from its content, never from its name. Everything is parsed, never run, and
bounded. A file that can't be read gives a sentence a person can act on.
"""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ...bots.documents import (
    CFB_SIGNATURE,
    DAMAGED,
    ENCRYPTED_PACKAGE_STREAMS,
    IMAGE_KINDS,
    MAX_CONTENT_TYPES_BYTES,
    MAX_PACKAGE_PARTS,
    MAX_UNPACKED_BYTES,
    PROTECTED,
    SNIFF_BYTES,
    TOO_LARGE,
    UNAVAILABLE,
    DocumentError,
    clean,
    compound_stream_names,
    docx_text,
    office_kind,
    pptx_text,
    sniff,
    xlsx_text,
)
from ...office.strict import transitional

# As much as the largest file that is opened (50 MB) can hold as plain text.
MAX_CHARACTERS = 50_000_000
PICTURE_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
)
# How much of a file is read in each encoding to show its words.
_HINT_BYTES = 1_000_000
_SOUND = "Sound can't be listened to here. A written transcript or notes of it can be read."
# Photos of an iPhone (HEIC) and AVIF pictures come in the container that videos use.
_PICTURE_BRANDS = frozenset(
    (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"avif", b"avis")
)
_VIDEO = (
    "The sound of a video can't be listened to here. Single pictures of it can be looked at with "
    "asset_view and timestamp_s when capability_status reports video_frames ready."
)


@dataclass
class Contents:
    """What a file holds: its text, and by name the files inside it that can be opened."""

    kind: str
    text: str = ""
    members: dict[str, Callable[[], bytes]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    whole: bool = True  # False when the file holds more text than was asked for or is kept
    #: Other spellings of names in ``members``, each with the one that stands there.
    other_names: dict[str, str] = field(default_factory=dict)


def bounded(blocks: Iterator[str]) -> str:
    """The joined blocks, up to just past the most that is kept."""
    parts, size = [], 0
    for block in blocks:
        parts.append(block)
        size += len(block)
        if size > MAX_CHARACTERS:
            break
    return "".join(parts)


def contents(data: bytes, encoding: str | None = None, *, most: int | None = None) -> Contents:
    """What the bytes hold; ``encoding`` is that of a text, or of the names in an archive, that don't say
    their own.

    ``most`` is how many characters are of use: a long workbook is read no further than that.
    DocumentError says why a file can't be read and what helps.
    """
    if not data:
        raise DocumentError("This file is empty.")
    try:
        held = _contents(data, encoding, min(most or MAX_CHARACTERS, MAX_CHARACTERS))
    except (DocumentError, MemoryError):
        raise
    except ImportError:
        raise DocumentError(UNAVAILABLE) from None
    except Exception:  # noqa: BLE001 - any parser failure means this file can't be read
        raise DocumentError(DAMAGED) from None
    if len(held.text) > MAX_CHARACTERS:
        held.text, held.whole = held.text[:MAX_CHARACTERS], False
        held.notes.append(
            f"The file goes on after these {MAX_CHARACTERS} characters, and that part can't be read "
            "here. Say so, unless another tool, such as a search or a script, covers the rest."
        )
    return held


def _contents(data: bytes, encoding: str | None, most: int) -> Contents:
    if data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06"):
        return _package(data, most, encoding)
    if data.startswith(CFB_SIGNATURE):
        return _compound(data)
    if data.startswith(b"{\\rtf"):
        from striprtf.striprtf import rtf_to_text

        from . import old_office

        text = rtf_to_text(data.decode("latin-1"), errors="replace")
        pictures = [old_office.PICTURES_NOT_READ] if b"\\pict" in data else []
        return Contents("RTF", clean(text), notes=pictures)
    if len(data) > 262 and data[257:262] == b"ustar" or data.startswith((b"\x1f\x8b", b"BZh")):
        return _tar(data)
    if data.startswith((b"Rar!", b"7z\xbc\xaf\x27\x1c", b"\xfd7zXZ")):
        raise DocumentError(
            "This kind of archive can't be opened here. Unpack it first, or pack the files as a ZIP."
        )
    if (
        sniff(data[:SNIFF_BYTES]) in IMAGE_KINDS
        or data.startswith((b"BM", b"II*\0", b"MM\0*"))
        or data[4:8] == b"ftyp"
        and data[8:12] in _PICTURE_BRANDS
    ):
        raise DocumentError("This is a picture, not a document. Look at it with asset_view.")
    if medium := _medium(data):
        raise DocumentError(medium)
    from .mail import is_mail, mail_contents

    if is_mail(data):
        return mail_contents(data)
    return _plain(data, encoding)


def _plain(data: bytes, given: str | None) -> Contents:
    """Text, in the encoding its bytes state or else the given one; a web page as its words."""
    from ...text_file_encoding import (
        UNKNOWN_ENCODING,
        decode_text_file,
        other_encoding_hint,
        usual_encoding,
    )
    from .markup import is_markup, markup_text

    text, encoding = decode_text_file(data)
    sample = text[:4096]
    if any(char < "\t" for char in sample):
        raise DocumentError(
            "This kind of file can't be read here. A copy exported as PDF, Word, Excel, CSV or "
            "plain text from the program that made it can be."
        )
    result = Contents("text")
    if encoding == UNKNOWN_ENCODING:
        usual = None if given else usual_encoding(data[:_HINT_BYTES])
        text = data.decode(given or usual or "utf-8", "replace")
        result.notes.append(
            f"This file is not saved as UTF-8; it was read as {given}. If its words make no sense, "
            "that is not its encoding."
            if given
            else f"This file is not saved as UTF-8; it was read as {usual}, the encoding older "
            "programs on this computer use. If its words make no sense, read it again with "
            f"{other_encoding_hint(data[:_HINT_BYTES])}."
            if usual
            else "This file is not saved as UTF-8, so the characters shown as \ufffd could not be "
            f"read. Never guess them: read it again with {other_encoding_hint(data[:_HINT_BYTES])}."
        )
    if is_markup(text):
        result.kind, text = "web page", markup_text(text)
    result.text = clean(text)
    return result


def _medium(data: bytes) -> str | None:
    head = data[:16]
    if head[4:8] == b"ftyp":
        return _SOUND if head[8:11] in (b"M4A", b"M4B") else _VIDEO
    if head.startswith(b"\x1aE\xdf\xa3") or head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return _VIDEO
    if (
        head.startswith((b"ID3", b"OggS", b"fLaC", b"#!AMR", b"\xff\xfb", b"\xff\xf3", b"\xff\xf1"))
        or head[:4] == b"RIFF"
        and head[8:12] == b"WAVE"
    ):
        return _SOUND
    return None


# ---------------------------------------------------------------- packages


def _entries(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    entries = archive.infolist()
    if (
        len(entries) > MAX_PACKAGE_PARTS
        or sum(entry.file_size for entry in entries) > MAX_UNPACKED_BYTES
    ):
        raise DocumentError(TOO_LARGE)
    return entries


def _reader(data: bytes, entry: zipfile.ZipInfo) -> Callable[[], bytes]:
    def read() -> bytes:
        if entry.flag_bits & 1:
            raise DocumentError(PROTECTED)
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive, archive.open(entry) as stream:
                content = stream.read(MAX_UNPACKED_BYTES + 1)
        except (zipfile.BadZipFile, NotImplementedError, EOFError, OSError, ValueError, zlib.error):
            raise DocumentError(DAMAGED) from None
        if len(content) > MAX_UNPACKED_BYTES:
            raise DocumentError(TOO_LARGE)
        return content

    return read


def _natural(name: str) -> list:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def _pictures(data: bytes, entries: list[zipfile.ZipInfo]) -> dict[str, Callable[[], bytes]]:
    found = [
        entry
        for entry in entries
        if PurePosixPath(entry.filename).suffix.lower() in PICTURE_SUFFIXES
        # Small pictures of the file itself, for a folder window.
        and not entry.filename.startswith(("docProps/", "Thumbnails/"))
    ]
    return {
        entry.filename: _reader(data, entry)
        for entry in sorted(found, key=lambda entry: _natural(entry.filename))
    }


# Templates, slide shows and files with macros are the same documents under another name.
_KIN = {
    b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml": (
        b"application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
        b"application/vnd.ms-word.document.macroEnabled.main+xml",
        b"application/vnd.ms-word.template.macroEnabledTemplate.main+xml",
    ),
    b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml": (
        b"application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml",
        b"application/vnd.openxmlformats-officedocument.presentationml.template.main+xml",
        b"application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml",
        b"application/vnd.ms-powerpoint.template.macroEnabled.main+xml",
    ),
}
_TYPES = "[Content_Types].xml"


def _ordinary(data: bytes) -> bytes:
    """The same package named as the ordinary document its readers open."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entry = archive.NameToInfo.get(_TYPES)
            if entry is None or entry.flag_bits & 1 or entry.file_size > MAX_CONTENT_TYPES_BYTES:
                return data
            declared = types = archive.read(entry)
            for ordinary, kin in _KIN.items():
                for name in kin:
                    types = types.replace(b'"' + name + b'"', b'"' + ordinary + b'"')
            if types == declared:
                return data
            entries = _entries(archive)
            if any(item.flag_bits & 1 for item in entries):
                raise DocumentError(PROTECTED)
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as copy:
                for item in entries:
                    copy.writestr(
                        item.filename, types if item.filename == _TYPES else archive.read(item)
                    )
            return out.getvalue()
    except (zipfile.BadZipFile, NotImplementedError, EOFError, zlib.error):
        raise DocumentError(DAMAGED) from None


def _package(data: bytes, most: int, encoding: str | None) -> Contents:
    from .open_document import open_document_text
    from .zip_names import zip_names

    data = _ordinary(data)
    if kind := office_kind(data):
        data = transitional(data)
        reader = {"docx": docx_text, "xlsx": xlsx_text, "pptx": pptx_text}[kind]
        found = reader(data, 0, most + 1)
        window = found[0] if isinstance(found, tuple) else found
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            pictures = _pictures(data, _entries(archive))
        label = {"docx": "Word", "xlsx": "Excel", "pptx": "PowerPoint"}[kind]
        return Contents(label, window.text, pictures, whole=len(window.text) <= most)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise DocumentError(DAMAGED) from None
    with archive:
        entries = _entries(archive)
        names = {entry.filename for entry in entries}
        if "mimetype" in names and (
            archive.read("mimetype").startswith(b"application/vnd.oasis.opendocument.")
        ):
            return Contents("OpenDocument", open_document_text(archive), _pictures(data, entries))
        if any(name.startswith("Index/") and name.endswith(".iwa") for name in names):
            return Contents(
                "Apple iWork",
                "",
                _pictures(data, entries),
                [
                    "The text of a Pages, Numbers or Keynote file can't be read here. Exported from "
                    "that program as PDF, Word, Excel or PowerPoint, it can be. A preview picture "
                    "in it shows its first page only."
                ],
            )
        files = [entry for entry in entries if not entry.is_dir()]
    if "xl/workbook.bin" in names:
        raise DocumentError(
            "This kind of Excel file (.xlsb) can't be read here. Saved from Excel as .xlsx it can be."
        )
    named = zip_names(files, encoding)
    listed = list(zip(named.names, files, strict=True))
    result = Contents(
        "ZIP archive",
        "".join(f"{name}\t{entry.file_size} bytes\n" for name, entry in listed),
        {name: _reader(data, entry) for name, entry in listed},
        [named.note] if named.note else [],
        other_names=named.others,
    )
    if any(entry.flag_bits & 1 for entry in files):
        result.notes.append(
            "Files in this archive are protected with a password, so they can't be opened. An "
            "archive packed without the password can be."
        )
    return result


def _tar(data: bytes) -> Contents:
    import tarfile

    def opened() -> tarfile.TarFile:
        return tarfile.open(fileobj=io.BytesIO(data), mode="r:*")

    try:
        listing = opened()
    except tarfile.TarError:
        raise DocumentError(
            "This compressed file can't be opened here. Unpack it first, or pack it as a ZIP."
        ) from None
    files, size = [], 0
    with listing:
        for entry in listing:
            size += entry.size
            if len(files) >= MAX_PACKAGE_PARTS or size > MAX_UNPACKED_BYTES:
                raise DocumentError(TOO_LARGE)
            if entry.isfile():
                files.append((entry.name, entry.size))

    def reader(name: str) -> Callable[[], bytes]:
        def read() -> bytes:
            with opened() as archive:
                stream = archive.extractfile(name)
                return stream.read(MAX_UNPACKED_BYTES) if stream else b""

        return read

    return Contents(
        "TAR archive",
        "".join(f"{name}\t{size} bytes\n" for name, size in files),
        {name: reader(name) for name, _size in files},
    )


# ---------------------------------------------------------------- compound files


def _compound(data: bytes) -> Contents:
    import olefile

    from . import mail, old_office

    names = compound_stream_names(data)
    if ENCRYPTED_PACKAGE_STREAMS <= names:
        raise DocumentError(PROTECTED)
    if names & {"Workbook", "Book"}:
        return Contents("Excel 97-2003", bounded(old_office.workbook_blocks(data)))
    with olefile.OleFileIO(io.BytesIO(data)) as file:
        if "WordDocument" in names:
            return Contents(
                "Word 97-2003",
                old_office.word_text(file),
                notes=[old_office.PICTURES_NOT_READ],
            )
        if "PowerPoint Document" in names:
            return Contents(
                "PowerPoint 97-2003",
                bounded(old_office.slide_blocks(file)),
                notes=[old_office.PICTURES_NOT_READ],
            )
        if "__properties_version1.0" in names:
            return mail.outlook_contents(file)
    raise DocumentError(
        "This kind of file can't be read here. A copy exported as PDF, Word, Excel, CSV or plain "
        "text from the program that made it can be."
    )
