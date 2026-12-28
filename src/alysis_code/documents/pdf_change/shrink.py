"""Make a PDF smaller: its pictures at the size they are looked at, and nothing twice."""

from __future__ import annotations

import io
from contextlib import closing

import pypdfium2 as pdfium
import pypdfium2.raw as raw
from pypdf import PdfWriter
from pypdf.errors import PyPdfError
from pypdf.generic import NameObject, NumberObject, StreamObject

from .glyphs import _get, refill
from .pages import saved

_DPI = 150
_QUALITY = 72
_PLAIN = {"/DeviceRGB": "RGB", "/DeviceGray": "L"}


def shrink(writer: PdfWriter) -> int:
    """Returns how many pictures became smaller."""
    shown = _shown_sizes(writer)
    smaller = 0
    for picture in writer._objects:
        if isinstance(picture, StreamObject) and picture.get("/Subtype") == "/Image":
            smaller += _shrink_picture(picture, shown.get(_key(picture)))
    try:
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    except PyPdfError:
        pass  # A reference to nothing, which some files have: then only the pictures count.
    for thing in writer._objects:
        # Only what was saved without any packing.
        if isinstance(thing, StreamObject) and "/Filter" not in thing and len(thing.get_data()) > 200:  # fmt: skip
            packed = thing.flate_encode()
            thing._data = packed._data
            thing[NameObject("/Filter")] = NameObject("/FlateDecode")
    return smaller


def _key(picture) -> tuple[int, int]:
    return int(_get(picture.get("/Width", 0))), int(_get(picture.get("/Height", 0)))


def _shown_sizes(writer: PdfWriter) -> dict[tuple[int, int], tuple[float, float]]:
    """How large pictures of each pixel size are at most on a page, in points."""
    sizes: dict[tuple[int, int], tuple[float, float]] = {}
    with closing(pdfium.PdfDocument(saved(writer))) as pdf:
        for page in pdf:
            for thing in page.get_objects((raw.FPDF_PAGEOBJ_IMAGE,), max_depth=8):
                left, bottom, right, top = thing.get_bounds()
                pixels = thing.get_px_size()
                width, height = sizes.get(pixels, (0.0, 0.0))
                # Turned pictures count with their longer side both ways.
                side = max(right - left, top - bottom)
                sizes[pixels] = (max(width, side), max(height, side))
    return sizes


def _shrink_picture(picture: StreamObject, shown: tuple[float, float] | None) -> bool:
    from PIL import Image

    color = _get(picture.get("/ColorSpace"))
    if (
        not isinstance(color, str)
        or color not in _PLAIN
        or _get(picture.get("/BitsPerComponent")) != 8
    ):
        return False  # Black and white scans and palettes are packed well as they are.
    if "/Mask" in picture or "/Decode" in picture:
        return False
    try:
        if picture.get("/Filter") in ("/DCTDecode", ["/DCTDecode"]):
            image = Image.open(io.BytesIO(picture._data))
            image.load()
        else:
            width, height = _key(picture)
            image = Image.frombytes(_PLAIN[color], (width, height), picture.get_data())
    except Exception:  # noqa: BLE001 - a picture that can't be read stays as it is
        return False
    if image.mode != _PLAIN[color]:
        return False
    if shown:
        largest = max(shown) / 72 * _DPI
        if max(image.size) > largest * 1.2:
            scale = largest / max(image.size)
            image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))), Image.Resampling.LANCZOS)  # fmt: skip
    packed = io.BytesIO()
    image.save(packed, format="JPEG", quality=_QUALITY, optimize=True)
    if packed.tell() > 0.9 * len(picture._data):
        return False
    refill(picture, packed.getvalue())
    picture[NameObject("/Filter")] = NameObject("/DCTDecode")
    picture[NameObject("/Width")] = NumberObject(image.width)
    picture[NameObject("/Height")] = NumberObject(image.height)
    return True
