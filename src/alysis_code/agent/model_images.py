"""Attached pictures in a form every model provider reads.

An attached picture stays in the conversation, so a provider that refuses it refuses every later
request of that chat too. PNG, JPEG and WebP are the formats Anthropic, OpenAI and Gemini all
take, and they compare the declared type with the actual bytes. A single picture may hold at most
4 MiB on hosted models and 5 MB after base64 on Amazon Bedrock, and no side may pass 8000 pixels:
https://platform.claude.com/docs/en/build-with-claude/vision
https://ai.google.dev/gemini-api/docs/image-understanding
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Any

# The largest file that is opened as a picture: photos and scans at full size stay below it.
MAX_IMAGE_BYTES = 50 * 1024 * 1024
# Models look at a picture scaled down to about this many pixels on its longer side, or fewer.
_SEEN_SIDE = 2048

_MAX_BYTES = 5 * 1024 * 1024 * 3 // 4
_MAX_SIDE = 8000
# Many pictures in one request may each have at most 3000 pixels a side.
_REDUCED_SIDES = (3000, 2000, 1400)
_JPEG_END = b"\xff\xd9"
_DIRECT_MODES = ("RGB", "RGBA", "L")


def _declared_by_bytes(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


class UnreadablePicture(ValueError):
    """The file holds no picture that can be opened: it is damaged, or in an unknown format."""


def _whole(raw: bytes, kind: str) -> bool:
    """Whether a provider can read the picture to its end, not only its first bytes.

    A provider refuses the whole request over a PNG or WebP with a fault anywhere in it. A JPEG
    that ends early is read everywhere, with grey in place of what is missing, so only one that
    can't be opened even then counts as broken.
    """
    from PIL import Image

    if kind == "image/jpeg":
        raw += _JPEG_END
    try:
        with Image.open(io.BytesIO(raw)) as picture:
            picture.verify()
        with Image.open(io.BytesIO(raw)) as picture:
            picture.load()
    except Exception:  # noqa: BLE001 - Pillow raises many types for a file it can't read.
        return False
    return True


def _eight_bit(picture: Any) -> Any:
    """A scan or measurement with more than 256 greys, darkest to brightest.

    A plain conversion cuts every value above 255 to white.
    """
    low, high = picture.getextrema()
    scale = 255 / (high - low) if high > low else 0
    return picture.convert("F").point(lambda value: value * scale - low * scale).convert("L")


# How the notes about pictures that a message shows begin (prompt_context.py), at its very end.
# The one on their files comes last. It stays for a model that doesn't see them: a tool can still
# change such a picture.
CLOSER_LOOK_NOTE = "[These attached pictures are larger than what you see of them:"
SHOWN_PICTURES_NOTE = "[Attachment context:"
PICTURE_FILES_NOTE = "[For a tool that needs the file, such as one that changes a picture:"
_SHOWN_NOTES = re.compile(
    rf"\s*(?:{re.escape(CLOSER_LOOK_NOTE)}(?:(?!\n\n).)*)?\s*{re.escape(SHOWN_PICTURES_NOTE)}[^\n]*\]"
    rf"(?=(?:\n\n{re.escape(PICTURE_FILES_NOTE)}[^\n]*\])?\Z)",
    re.DOTALL,
)


def without_shown_picture_notes(text: str) -> str:
    """A message's text for a model that gets none of its pictures.

    Told to use what the pictures show, such a model may make up what is in them.
    """
    return _SHOWN_NOTES.sub("", text)


@dataclass(frozen=True)
class PictureFacts:
    """What the model can't tell from a picture it sees scaled down, or only in part."""

    width: int
    height: int
    frames: int

    @property
    def shown_in_full(self) -> bool:
        return max(self.width, self.height) <= _SEEN_SIDE and self.frames == 1


def picture_facts(raw: bytes) -> PictureFacts | None:
    """The size, as it is held, and the frames or pages of a picture; None if it doesn't open."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(raw)) as picture:
            width, height = picture.size
            if picture.getexif().get(0x0112, 1) in (5, 6, 7, 8):
                width, height = height, width
            return PictureFacts(width, height, getattr(picture, "n_frames", 1))
    except Exception:  # noqa: BLE001 - Pillow raises many types for a file it can't read.
        return None


def on_paper(picture: Any) -> Any:
    """An opened picture as RGB, the way a person sees it: with white behind clear parts."""
    from PIL import Image

    if picture.mode.startswith(("I", "F")):
        picture = _eight_bit(picture)
    if not picture.has_transparency_data:
        return picture.convert("RGB")
    picture = picture.convert("RGBA")
    paper = Image.new("RGB", picture.size, "white")
    paper.paste(picture, mask=picture.getchannel("A"))
    return paper


def picture_for_models(raw: bytes) -> tuple[bytes, str]:
    """The bytes and type to send. A picture providers already take is returned unchanged.

    One with a small fault that still opens is saved anew, without the fault. Raises
    ``UnreadablePicture`` for one that doesn't open.
    """
    from PIL import Image, ImageOps

    known = _declared_by_bytes(raw)
    try:
        with Image.open(io.BytesIO(raw + _JPEG_END if known == "image/jpeg" else raw)) as source:
            fits = known and len(raw) <= _MAX_BYTES and max(source.size) <= _MAX_SIDE
            if fits and _whole(raw, known):
                return raw, known
            if source.mode in _DIRECT_MODES:
                # Before anything copies it: a JPEG is even read at the smaller size.
                source.thumbnail((_MAX_SIDE, _MAX_SIDE))
            picture = ImageOps.exif_transpose(source)
            if picture.mode.startswith(("I", "F")):
                picture = _eight_bit(picture)
            elif picture.mode not in _DIRECT_MODES:
                picture = picture.convert("RGBA")
            picture.thumbnail((_MAX_SIDE, _MAX_SIDE))
    except Exception as exc:  # noqa: BLE001 - Pillow raises many types for a file it can't read.
        raise UnreadablePicture("This picture can't be opened.") from exc

    if len(raw) <= _MAX_BYTES:
        buffer = io.BytesIO()
        picture.save(buffer, format="PNG")
        if buffer.tell() <= _MAX_BYTES:
            return buffer.getvalue(), "image/png"
    if picture.mode == "RGBA":
        picture = on_paper(picture)
    for side in _REDUCED_SIDES:
        picture.thumbnail((side, side))
        buffer = io.BytesIO()
        picture.save(buffer, format="JPEG", quality=90)
        if buffer.tell() <= _MAX_BYTES:
            break
    return buffer.getvalue(), "image/jpeg"
