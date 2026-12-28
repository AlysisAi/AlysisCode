"""One PDF from several files, or from chosen pages: PDFs, Office files and pictures."""

from __future__ import annotations

import hashlib
import io
import re
import tempfile
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from alysis_code.execution_deadline import deadline_timeout_or_raise
from alysis_code.office import FORMATS, MACRO_FORMATS
from alysis_code.patient_wait import OFFICE_CONVERSION

from .__main__ import (
    MAX_PDF_BYTES,
    _check_execution,
    _path,
    _pictures,
    _render,
    _shown_path,
    _source_path,
    save_when_allowed,
)

_OFFICE = {f".{name}" for name in (*FORMATS, *MACRO_FORMATS)}
_PICTURES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif"}
_MAX_PARTS = 100
_MAX_JOINED_PAGES = 5000
_JOINING_SECONDS = 180
#: How many Office files one start of LibreOffice turns into PDFs.
_TOGETHER = 10
_PAGE = (595.28, 841.89)  # A4 in points
_MARGIN = 28.35  # 1 cm


class Part(NamedTuple):
    path: str
    pages: str | None


def check_parts(value: object) -> list[Part]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_PARTS:
        raise ValueError(f"sources lists 1 to {_MAX_PARTS} files.")
    parts = []
    for part in value:
        if (
            not isinstance(part, dict)
            or set(part) - {"path", "pages"}
            or not isinstance(part.get("path"), str)
            or not part["path"]
            or not isinstance(part.get("pages", ""), str)
        ):
            raise ValueError('Each of sources is {"path": "file.pdf"}, with pages where needed.')
        suffix = Path(part["path"]).suffix.lower()
        if suffix not in {".pdf", *_OFFICE, *_PICTURES}:
            raise ValueError(
                f"{part['path']} can't be put into a PDF as it is. sources takes PDF, DOCX, XLSX "
                "and PPTX files and pictures; create one of those from it first."
            )
        parts.append(Part(part["path"], part.get("pages") or None))
    return parts


def _chosen(pages: str | None, count: int, name: str) -> list[int]:
    """The zero-based pages that ``pages`` names, in its order."""
    if pages is None:
        return list(range(count))
    chosen: list[int] = []
    for piece in pages.split(","):
        match = re.fullmatch(r"\s*(\d{1,6})\s*(?:-\s*(\d{1,6})?\s*)?", piece)
        if match is None:
            raise ValueError('pages must look like "3", "2-4", "5-" or "3,1-2".')
        first = int(match[1])
        last = int(match[2]) if match[2] else count if "-" in piece else first
        if not 1 <= first <= last <= count:
            raise ValueError(f"{name} has {count} pages, so {piece.strip()} can't be taken.")
        chosen += range(first - 1, last)
    return chosen


def _picture_as_pdf(data: bytes, name: str) -> bytes:
    """The picture as large as it fits on an upright or lying A4 page, a page for each frame."""
    from PIL import Image, ImageOps, ImageSequence
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen.canvas import Canvas

    from alysis_code.agent.model_images import on_paper

    stream = io.BytesIO()
    canvas = Canvas(stream)
    try:
        with Image.open(io.BytesIO(data)) as picture:
            # The frames of a scan are its pages; those of an animation are not.
            pages = ImageSequence.Iterator(picture) if picture.format == "TIFF" else [picture]
            for frame in pages:
                page = on_paper(ImageOps.exif_transpose(frame))
                size = _PAGE if page.height >= page.width else _PAGE[::-1]
                room = [side - 2 * _MARGIN for side in size]
                # A small picture isn't blown up past the 96 pixels an inch of a screen.
                scale = min(room[0] / page.width, room[1] / page.height, 72 / 96)
                width, height = page.width * scale, page.height * scale
                if picture.format == "JPEG":  # Kept as small as a photo is.
                    photo = io.BytesIO()
                    page.save(photo, format="JPEG", quality=92)
                    page = Image.open(photo)
                canvas.setPageSize(size)
                canvas.drawImage(
                    ImageReader(page),
                    (size[0] - width) / 2,
                    (size[1] - height) / 2,
                    width,
                    height,
                )
                canvas.showPage()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{name} can't be opened as a picture, so nothing was written.") from exc
    canvas.save()
    return stream.getvalue()


def _office_as_pdf(files: dict[str, bytes], stage: Path, **execution) -> dict[str, bytes]:
    """The Office files as PDFs with their own look, by the same names."""
    from alysis_code.office import office_format, renderer_path
    from alysis_code.office.__main__ import _package
    from alysis_code.office.macros import without_macros
    from alysis_code.office.rendering import _cancellation, _check_renderable, _convert

    if not files:
        return {}
    executable = renderer_path()
    if executable is None:
        raise ValueError(
            "Nothing was written: putting an Office file into a PDF needs LibreOffice, which this "
            "computer doesn't have. PDFs and pictures can be joined without it."
        )
    snapshots = {}
    for number, (name, data) in enumerate(files.items()):
        snapshot = stage / f"{number}.{office_format(name)}"
        try:
            _package(data)
            snapshot.write_bytes(without_macros(data))
            _check_renderable(snapshot)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
        snapshots[name] = snapshot
    converted = stage / "converted"
    converted.mkdir()
    waiting = list(snapshots.values())
    with _cancellation():
        for start in range(0, len(waiting), _TOGETHER):
            _check_execution(**execution)
            _convert(
                executable,
                waiting[start : start + _TOGETHER],
                converted,
                stage / f"profile-{start}",
                timeout_seconds=deadline_timeout_or_raise(
                    execution.get("execution_deadline"),
                    OFFICE_CONVERSION.longest_s,
                    reserve_seconds=1.0,
                    operation="document_operation",
                ),
                cancel_check=execution.get("cancel_check"),
            )
    results = {}
    for name, snapshot in snapshots.items():
        pdf = converted / f"{snapshot.stem}.pdf"
        if not pdf.is_file() or pdf.is_symlink():
            raise ValueError(f"{name} could not be turned into a PDF, so nothing was written.")
        results[name] = pdf.read_bytes()
    return results


def write_joined(parts: list[dict], target: Path) -> dict:
    """Write the pages; returns where each file's pages are and what could not come along.

    Runs in the separate PDF program. Each part has its path, the pages wanted and the file to read.
    """
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw

    from . import joined_links
    from .pdf_change.settle import settled
    from .pdf_reading import open_failure, open_pdf

    placed, notes, links, bookmarks, layers = [], [], [], [], []
    with closing(pdfium.PdfDocument.new()) as joined:
        for part in parts:
            name = part["path"]
            data = Path(part["file"]).read_bytes()
            try:
                with open_pdf(data) as pdf:
                    chosen = _chosen(part["pages"], len(pdf), name)
                    signed = raw.FPDF_GetSignatureCount(pdf) > 0
                    attached = raw.FPDFDoc_GetAttachmentCount(pdf) > 0
                if len(joined) + len(chosen) > _MAX_JOINED_PAGES:
                    raise ValueError(f"One PDF can get at most {_MAX_JOINED_PAGES} pages.")
                try:
                    data, had_form, own_layers = settled(data, len(layers))
                except ValueError as exc:
                    raise ValueError(f"{name}: {exc}") from exc
                first = len(joined)
                with open_pdf(data) as pdf:
                    leading = joined_links.read(pdf, chosen, first)
                    if chosen:
                        joined.import_pages(pdf, chosen)
            except pdfium.PdfiumError as exc:
                raise ValueError(f"{name}: {open_failure(exc)} Nothing was written.") from exc
            links += leading["links"]
            bookmarks += leading["bookmarks"]
            layers += own_layers
            if had_form:
                # Fields belong to the file, not to its pages, and two files can use one name.
                notes.append(f"{name}: what its form fields hold is now fixed text.")
            if signed:
                notes.append(f"{name}: its digital signature doesn't carry over.")
            if lost := sum(link["to"] is None for link in leading["links"]):
                notes.append(f"{name}: links to pages that weren't taken are gone: {lost}.")
            if lost := leading["bookmarks_lost"]:
                notes.append(
                    f"{name}: bookmarks that lead to none of the pages taken are gone: {lost}."
                )
            if attached:
                notes.append(f"{name}: the files attached to it don't carry over.")
            last = len(joined)
            pages = str(last) if last == first + 1 else f"{first + 1}-{last}"
            placed.append({"path": name, "pages_in_output": pages})
        joined.save(target)
    return {
        "sources": placed,
        "notes": list(dict.fromkeys(notes)),
        "links": links,
        "bookmarks": bookmarks,
        "layers": layers,
    }


def _joined(parts: list[Part], pdfs: dict[str, bytes], stage: Path, **execution):
    """The joined file, where each part's pages are in it, and notes for the person."""
    from . import pdf_program

    files = {}
    for number, (name, data) in enumerate(pdfs.items()):
        files[name] = stage / f"part-{number}.pdf"
        files[name].write_bytes(data)
    joined = stage / "joined.pdf"
    asked = [part._asdict() | {"file": str(files[part.path])} for part in parts]
    result = pdf_program.run(
        {"work": "join", "parts": asked, "output": str(joined)}, _JOINING_SECONDS, **execution
    )
    leading = {name: result[name] for name in ("links", "bookmarks", "layers")}
    if any(leading.values()):
        connected = stage / "connected.pdf"
        try:
            pdf_program.run(
                {"work": "connect", "source": str(joined), "output": str(connected), **leading},
                _JOINING_SECONDS,
                **execution,
            )
            joined = connected
        except ValueError as exc:
            if any(layer["off"] or layer["rules"] for layer in result["layers"]):
                raise ValueError(
                    "Nothing was written: these files have hidden layers, which would show in the "
                    "new PDF."
                ) from exc
            # The pages are whole, so the person gets them, and is told what is missing.
            result["notes"].append(
                "Bookmarks, and links from one page to another, could not be kept in this PDF."
            )
    return joined, result["sources"], result["notes"]


def join_as_pdf(
    root: Path,
    parts: list[Part],
    output_name: str,
    preview_name: str,
    *,
    write_guard=None,
    replaces: str | None = None,
    **execution,
) -> dict:
    """Save the files, or the chosen pages of them, one after another as one PDF."""
    from alysis_code.office.__main__ import _read

    output = _path(root, output_name)
    preview = _path(root, preview_name)
    if output.suffix.lower() != ".pdf":
        raise ValueError("PDF output must use the .pdf extension.")
    files = {}
    for part in parts:
        if part.path not in files:
            _check_execution(**execution)
            files[part.path] = _read(_source_path(root, part.path), MAX_PDF_BYTES)
    with tempfile.TemporaryDirectory(prefix=".alysis-pdf-", dir=root) as temp:
        stage = Path(temp)
        office = {
            name: data for name, data in files.items() if Path(name).suffix.lower() in _OFFICE
        }
        pdfs = _office_as_pdf(office, stage, **execution)
        for name, data in files.items():
            if name not in office:
                pdf = Path(name).suffix.lower() == ".pdf"
                pdfs[name] = data if pdf else _picture_as_pdf(data, name)
        staged, placed, notes = _joined(parts, pdfs, stage, **execution)
        pages = stage / "preview"
        pages.mkdir()
        result = _render(staged, pages, first_pages=True, **execution)
        ready, pictures = staged.read_bytes(), _pictures(pages)
    save_when_allowed(
        root,
        ready,
        output_name,
        pictures,
        preview_name,
        made_from=files,
        write_guard=write_guard,
        replaces=replaces,
        **execution,
    )
    for page in result["pages"]:
        page["image"] = str((preview / page["image"]).relative_to(root))
    return result | {
        "status": "created",
        "pdf": _shown_path(root, output),
        "pdf_sha256": hashlib.sha256(ready).hexdigest(),
        "sources": placed,
        **({"notes": notes} if notes else {}),
        "next": "The pages look as they do in their files, so a file you checked before needs no "
        "second check here. Look with asset_view only at pages you haven't seen.",
    }
