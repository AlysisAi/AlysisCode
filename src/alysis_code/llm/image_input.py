"""Whether a client's model reads images, and how many of them one request may carry.

A provider refuses the whole request when a text-only model is sent an image, and the image stays
in the conversation, so every later request of that chat fails the same way. Requests to such a
model carry a short note in place of each image instead (``agent.llm_calls``).

Only a declared capability counts. A model the registry knows nothing about keeps receiving
images and its provider decides: a missing vision flag is not evidence that a model can't see.
"""

from __future__ import annotations

import base64
import functools
import io
from typing import Any

from .output_limit import _GUESSED_SOURCE_SUFFIX, declared_model_limit

# What every provider that takes images reads. WebP and others are taken only by some.
_COMMON_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif")
# For a model that declares no limit of its own. Providers refuse a request that is too large, some
# from 20 MB, and base64 makes a picture a third larger. The pictures stay in the chat, so every
# later request would be refused too.
_UNDECLARED_REQUEST_BYTES = 12 * 1024 * 1024
_LONGEST_SIDES = (2048, 1536, 1024)
_UNDECLARED_SOURCES = frozenset({"", "fallback"})


def declared_text_only(model_meta: Any) -> bool:
    """Whether a metadata source declares that the model takes no image input."""
    if getattr(model_meta, "supports_vision", None) is not False:
        return False
    source = getattr(model_meta, "field_sources", {}).get("supports_vision")
    return (
        isinstance(source, str)
        and source not in _UNDECLARED_SOURCES
        and not source.endswith(_GUESSED_SOURCE_SUFFIX)
    )


def bind_image_input(client: Any, model_meta: Any) -> None:
    """Remember, with the client's current model, what is declared about its image input."""
    model = getattr(client, "model", None)
    client._text_only_model = model if declared_text_only(model_meta) else None
    client._image_limits = (
        model,
        declared_model_limit(model_meta, "max_image_count"),
        declared_model_limit(model_meta, "max_image_bytes"),
    )


def reads_text_only(client: Any) -> bool:
    """Whether the client's current model was declared text-only when the client was bound.

    A model changed in place without binding again is never treated as text-only, so a stale
    binding can't take images away from a model that reads them.
    """
    model = getattr(client, "_text_only_model", None)
    return isinstance(model, str) and model == getattr(client, "model", None)


def request_image_limits(client: Any) -> tuple[int | None, int]:
    """The most images, and bytes of images, one request to the client's current model may carry."""
    limits = getattr(client, "_image_limits", None)
    if not isinstance(limits, tuple) or limits[0] != getattr(client, "model", None):
        return None, _UNDECLARED_REQUEST_BYTES
    return limits[1], limits[2] or _UNDECLARED_REQUEST_BYTES


@functools.lru_cache(maxsize=32)
def fitted_image_url(url: str, most_bytes: int) -> str:
    """The same picture as an inline PNG, JPEG or GIF of at most ``most_bytes``, where possible.

    A phone photo alone can be larger than all the images one request may carry. A picture that
    fits already is returned as it is, and so is one that can't be decoded here.
    """
    head, marker, data = url.partition(";base64,")
    if not marker or not head.startswith("data:"):
        return url
    if head.removeprefix("data:") in _COMMON_IMAGE_TYPES and len(data) * 3 // 4 <= most_bytes:
        return url
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(base64.b64decode(data))) as original:
            picture = ImageOps.exif_transpose(original).convert("RGBA")
    except (OSError, ValueError, Image.DecompressionBombError):
        return url
    opaque = Image.new("RGB", picture.size, "white")
    opaque.paste(picture, mask=picture.getchannel("A"))
    for side in _LONGEST_SIDES:
        opaque.thumbnail((side, side))
        for quality in (90, 75):
            encoded = io.BytesIO()
            opaque.save(encoded, format="JPEG", quality=quality)
            if encoded.tell() <= most_bytes:
                break
        else:
            continue
        break
    return "data:image/jpeg;base64," + base64.b64encode(encoded.getvalue()).decode("ascii")
