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
from typing import Any

from ..config import ConfigError

_MAX_BYTES = 5 * 1024 * 1024 * 3 // 4
_MAX_SIDE = 8000
# Many pictures in one request may each have at most 3000 pixels a side.
_REDUCED_SIDES = (3000, 2000, 1400)
_DIRECT_MODES = ("RGB", "RGBA", "L")


def _declared_by_bytes(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _eight_bit(picture: Any) -> Any:
    """A scan or measurement with more than 256 greys, darkest to brightest.

    A plain conversion cuts every value above 255 to white.
    """
    low, high = picture.getextrema()
    scale = 255 / (high - low) if high > low else 0
    return picture.convert("F").point(lambda value: value * scale - low * scale).convert("L")


def picture_for_models(raw: bytes, *, name: str) -> tuple[bytes, str]:
    """The bytes and type to send. A picture providers already take is returned unchanged."""
    from PIL import Image, ImageOps

    known = _declared_by_bytes(raw)
    try:
        with Image.open(io.BytesIO(raw)) as source:
            if known and len(raw) <= _MAX_BYTES and max(source.size) <= _MAX_SIDE:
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
        if known and len(raw) <= _MAX_BYTES:
            return raw, known
        raise ConfigError(
            f"This picture can't be opened: {name}. Save it as PNG or JPEG and attach it again."
        ) from exc

    if len(raw) <= _MAX_BYTES:
        buffer = io.BytesIO()
        picture.save(buffer, format="PNG")
        if buffer.tell() <= _MAX_BYTES:
            return buffer.getvalue(), "image/png"
    if picture.mode == "RGBA":
        paper = Image.new("RGB", picture.size, "white")
        paper.paste(picture, mask=picture.getchannel("A"))
        picture = paper
    for side in _REDUCED_SIDES:
        picture.thumbnail((side, side))
        buffer = io.BytesIO()
        picture.save(buffer, format="JPEG", quality=90)
        if buffer.tell() <= _MAX_BYTES:
            break
    return buffer.getvalue(), "image/jpeg"
