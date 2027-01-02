"""The text and images of an ACP ``session/prompt``.

The agent advertises text, images, resource links and embedded text resources
(``embeddedContext``); audio is not advertised, so a host that sends it gets a clear error instead
of a turn that silently ignores it.

A text or embedded-resource block whose ``annotations.audience`` leaves out ``"user"`` is meant for
the model only: text the host added to the person's message (the time, passages recalled from
earlier conversations, notes). It is the prompt's context, kept apart from the person's request, so
checks that read the request never take it for something the person asked.

A context text block marked ``_meta.alysis.keep: true`` is one the host allows to stay in the
conversation once sent (the time, the owl's own settings): it is kept apart as ``kept``, so the
engine can keep it where it was sent and later requests start the same way.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .errors import invalid_params

MAX_PROMPT_CHARS = 512 * 1024
# What Owls lets a person attach to one message: 10 images, 10 MB each and 40 MB together.
MAX_PROMPT_IMAGES = 10
MAX_PROMPT_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PROMPT_IMAGES_BYTES = 40 * 1024 * 1024
# The image types the engine sends to a model, with the extension each is saved under.
PROMPT_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


@dataclass(frozen=True)
class PromptImage:
    mime_type: str
    data: bytes
    # From an earlier message, sent again with a rebuilt history.
    earlier: bool = False


# In a chat with other tables before it, a bare list of paths was passed over, and "add a total" was
# answered from an earlier message's numbers.
ATTACHED_NOW = (
    "The person attached this to the message they just sent. A request in it that names nothing "
    "else is about this, not about what came earlier in the chat:"
)


@dataclass(frozen=True)
class Prompt:
    text: str
    images: tuple[PromptImage, ...]
    # Text the host added for the model only, apart from the person's request, in prompt order.
    context: tuple[str, ...] = ()
    history: str = ""
    attachments: str = ""
    # Context the host allows to stay in the conversation once sent, in prompt order.
    kept: tuple[str, ...] = ()
    # Context that stays too, but is said of this one message, such as its time.
    kept_moments: tuple[str, ...] = ()


def read_prompt(blocks: Any, *, owl: bool = False) -> Prompt:
    """The prompt's request, its context and its images. A prompt may be images alone.

    A plain ACP prompt of context alone runs as a request. Owls always separate file content
    and host context, including on turns where the person attached something without typing.
    """
    if not isinstance(blocks, list) or not blocks:
        raise invalid_params("prompt must be a non-empty list of content blocks.")
    image_blocks = [
        (index, block)
        for index, block in enumerate(blocks)
        if isinstance(block, Mapping) and block.get("type") == "image"
    ]
    if len(image_blocks) > MAX_PROMPT_IMAGES:
        raise invalid_params(f"A prompt takes at most {MAX_PROMPT_IMAGES} images.")
    images, unreadable = _images(image_blocks, owl=owl)
    if sum(len(image.data) for image in images) > MAX_PROMPT_IMAGES_BYTES:
        raise invalid_params(f"A prompt takes at most {MAX_PROMPT_IMAGES_BYTES} bytes of images.")
    # Read whole first, so a malformed block is named by its place in the prompt.
    whole = prompt_text(blocks, allow_empty=bool(images or unreadable))
    marked = [
        is_context_block(block) or (owl and block["type"] in {"resource", "resource_link"})
        for block in blocks
    ]
    request = [block for block, context in zip(blocks, marked, strict=True) if not context]
    if not any(marked) and not unreadable:
        return Prompt(text=whole, images=images)
    if not images and not _has_words(request):
        if not owl:
            return Prompt(text=whole, images=images)
        if not unreadable and not any(
            block["type"] in {"resource", "resource_link"} for block in blocks
        ):
            raise invalid_params("The prompt has only context and no request.")
        request = [{"type": "text", "text": "[Files attached without a written request.]"}]
    context: list[str] = [unreadable] if unreadable else []
    kept: list[str] = []
    kept_moments: list[str] = []
    history = ""
    attachments = ""
    for index, (block, is_context) in enumerate(zip(blocks, marked, strict=True)):
        if not is_context:
            continue
        part = _part(block, index=index)
        if not part.strip():
            continue
        meta = block.get("_meta")
        flags = meta.get("alysis") if isinstance(meta, Mapping) else None
        if (
            owl
            and block["type"] == "text"
            and isinstance(flags, Mapping)
            and flags.get("owlHistory") is True
        ):
            if history:
                raise invalid_params("A prompt can carry only one conversation history.")
            history = part
        elif (
            block["type"] == "text"
            and isinstance(flags, Mapping)
            and flags.get("keep") is True
            and flags.get("owlAttachments") is not True
        ):
            (kept_moments if owl and flags.get("owlMoment") is True else kept).append(part)
        else:
            attached = (
                owl
                and block["type"] == "text"
                and block["annotations"]["audience"] == ["assistant"]
                and isinstance(flags, Mapping)
                and flags.get("owlAttachments") is True
            )
            if attached:
                attachments = part
                part = f"{ATTACHED_NOW}\n{part}"
            context.append(part)
    return Prompt(
        text=prompt_text(request, allow_empty=bool(images)),
        images=images,
        context=tuple(context),
        history=history,
        attachments=attachments,
        kept=tuple(kept),
        kept_moments=tuple(kept_moments),
    )


def is_context_block(block: Mapping[str, Any]) -> bool:
    """Whether a text or resource block is meant for the model only: its annotations name
    an audience without the user."""
    if block.get("type") not in {"text", "resource", "resource_link"}:
        return False
    annotations = block.get("annotations")
    audience = annotations.get("audience") if isinstance(annotations, Mapping) else None
    if not isinstance(audience, list) or not audience:
        return False
    return all(isinstance(role, str) for role in audience) and "user" not in audience


def _has_words(blocks: list[Any]) -> bool:
    return any(
        isinstance(block, Mapping)
        and block.get("type") in {"text", "resource", "resource_link"}
        and _part(block, index=index).strip()
        for index, block in enumerate(blocks)
    )


def prompt_text(blocks: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(blocks, list) or not blocks:
        raise invalid_params("prompt must be a non-empty list of content blocks.")
    parts: list[str] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, Mapping):
            raise invalid_params(f"prompt[{index}] must be a content block.")
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise invalid_params(f"prompt[{index}] needs text.")
            parts.append(text)
        elif kind == "resource_link":
            parts.append(_resource_link(block, index=index))
        elif kind == "resource":
            parts.append(_embedded_resource(block, index=index))
        elif kind == "image":
            continue
        elif kind == "audio":
            raise invalid_params("This agent does not take audio content in a prompt.")
        else:
            raise invalid_params(f"prompt[{index}] has an unknown content type.")
    text = "\n\n".join(part for part in parts if part)
    if not text.strip() and not allow_empty:
        raise invalid_params("The prompt has no text.")
    if len(text) > MAX_PROMPT_CHARS:
        raise invalid_params("The prompt is too long.")
    return text


def _part(block: Mapping[str, Any], *, index: int) -> str:
    """The text one text, resource-link or embedded-resource block contributes."""
    kind = block.get("type")
    if kind == "text":
        text = block.get("text")
        if not isinstance(text, str):
            raise invalid_params(f"prompt[{index}] needs text.")
        return text
    if kind == "resource_link":
        return _resource_link(block, index=index)
    if kind == "resource":
        return _embedded_resource(block, index=index)
    return ""


def _is_earlier(block: Mapping[str, Any]) -> bool:
    meta = block.get("_meta")
    alysis = meta.get("alysis") if isinstance(meta, Mapping) else None
    return isinstance(alysis, Mapping) and alysis.get("earlier") is True


def _images(
    blocks: list[tuple[int, Mapping[str, Any]]], *, owl: bool
) -> tuple[tuple[PromptImage, ...], str]:
    """The prompt's images and, for an owl, what to say of those that can't be opened.

    A person's picture is typed by its file name, which is often wrong: a WebP saved as .jpg. An
    owl gets it as what its bytes are, and one that is no readable picture never costs the person
    the rest of their message.
    """
    images: list[PromptImage] = []
    unreadable = 0
    for index, block in blocks:
        raw = _image_bytes(block, index=index)
        mime_type = str(block["mimeType"])
        if not _looks_like(mime_type, raw):
            actual = next((kind for kind in PROMPT_IMAGE_TYPES if _looks_like(kind, raw)), None)
            if not owl:
                raise invalid_params(f"prompt[{index}] is not the {mime_type} image it says it is.")
            if actual is None:
                # The person was told of an earlier one when they sent it.
                unreadable += not _is_earlier(block)
                continue
            mime_type = actual
        images.append(PromptImage(mime_type=mime_type, data=raw, earlier=_is_earlier(block)))
    note = (
        f"[{unreadable} attached image(s) could not be opened: the file is damaged or is not a PNG, "
        "JPEG, GIF or WebP picture. Say so in your reply, and never describe it.]"
        if unreadable
        else ""
    )
    return tuple(images), note


def _image_bytes(block: Mapping[str, Any], *, index: int) -> bytes:
    mime_type = block.get("mimeType")
    data = block.get("data")
    if not isinstance(mime_type, str) or mime_type not in PROMPT_IMAGE_TYPES:
        raise invalid_params(
            f"prompt[{index}] is an image of a type the agent doesn't take; use PNG, JPEG, GIF or WebP."
        )
    if not isinstance(data, str) or not data:
        raise invalid_params(f"prompt[{index}] needs the image's data.")
    if len(data) > (MAX_PROMPT_IMAGE_BYTES + 2) // 3 * 4:
        raise invalid_params(f"prompt[{index}] is an image over {MAX_PROMPT_IMAGE_BYTES} bytes.")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise invalid_params(f"prompt[{index}] has image data that isn't base64.") from exc
    if not raw:
        raise invalid_params(f"prompt[{index}] needs the image's data.")
    if len(raw) > MAX_PROMPT_IMAGE_BYTES:
        raise invalid_params(f"prompt[{index}] is an image over {MAX_PROMPT_IMAGE_BYTES} bytes.")
    return raw


def _looks_like(mime_type: str, raw: bytes) -> bool:
    """Whether the bytes start the way the named image type does, so a model is never sent an
    image its provider would refuse as malformed."""
    if mime_type == "image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if mime_type == "image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if mime_type == "image/gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if mime_type == "image/webp":
        return raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def _resource_link(block: Mapping[str, Any], *, index: int) -> str:
    uri = block.get("uri")
    if not isinstance(uri, str) or not uri:
        raise invalid_params(f"prompt[{index}] needs a uri.")
    name = block.get("title") or block.get("name")
    return f"[{name}]({uri})" if isinstance(name, str) and name and name != uri else uri


def _embedded_resource(block: Mapping[str, Any], *, index: int) -> str:
    resource = block.get("resource")
    if not isinstance(resource, Mapping):
        raise invalid_params(f"prompt[{index}] needs a resource.")
    uri = resource.get("uri")
    text = resource.get("text")
    if not isinstance(uri, str) or not uri:
        raise invalid_params(f"prompt[{index}] needs a resource uri.")
    if not isinstance(text, str):
        # A binary (blob) resource has no text to read; it is referred to by its address.
        return uri
    longest = max((m.end() - m.start() for m in re.finditer(r"`{3,}", text)), default=2)
    fence = "`" * (longest + 1)
    return f"{uri}\n{fence}\n{text}\n{fence}"
