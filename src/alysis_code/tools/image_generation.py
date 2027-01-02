from __future__ import annotations

import base64
import binascii
import hashlib
import io
import ipaddress
import math
import os
import socket
import struct
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..branding import env_get
from ..cancellation import run_interruptible_read
from ..config import IMAGE_QUALITIES, AppConfig, ImageGenerationConfig
from ..error_text import sanitize_error_summary
from ..host_file_handles import open_host_file_read
from ..http_env import EnvProxyClient
from ..llm.managed_gateway_tls import managed_pictures_trust
from ..profiles import get_active_profile, resolve_effective_base_url
from ..project_folders import containing_root
from ..provider_url import is_alysis_gateway_url
from .picture_notes import without_notes

_OUTPUT_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
# The sizes the image request takes: square, landscape and portrait, or the provider's choice.
SIZES = ("auto", "1024x1024", "1536x1024", "1024x1536")
_SIZES = frozenset(SIZES)
_BACKGROUNDS = frozenset({"auto", "opaque", "transparent"})
# Source pictures an edit request can send as they are, by the format their bytes decode as.
_SOURCE_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}
# A phone writes MPO: a JPEG with a second picture (its light or depth) behind the first.
_READABLE_SOURCE_FORMATS = (*_SOURCE_FORMATS, "MPO", "GIF")
# The longest side of a picture to change that an image service reads; none draws larger. Sent
# larger, a photo only takes longer to send, and a 4K one ran the account's service out of memory.
_SOURCE_LONGEST_SIDE = 2048
_EXIF_ORIENTATION = 0x0112
_PROVIDER_CODE_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_.-")


class ImageGenerationError(RuntimeError):
    """A refused or failed image request.

    ``status_code`` and ``provider_error_code`` are set when the image provider answered with an
    error: its HTTP status and its own short error code (a closed token, never its text), so a
    caller can tell a usage limit from other refusals without reading the message.
    """

    def __init__(
        self,
        message: object = "",
        *,
        status_code: int | None = None,
        provider_error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider_error_code = provider_error_code


@dataclass(frozen=True)
class ImageEndpoint:
    """A model connection the image request may reuse: its endpoint, key and headers.

    Without one, the active profile is used, as for the agent's own session.
    """

    base_url: str
    api_key: str = field(repr=False)
    extra_headers: dict[str, str] = field(default_factory=dict, repr=False)


def _load_image_decoder() -> tuple[Any, type[OSError]]:
    from PIL import Image, UnidentifiedImageError

    return Image, UnidentifiedImageError


def plan_image_output_paths(
    *,
    root: Path,
    output_path: str,
    count: int,
) -> tuple[tuple[Path, str], ...]:
    root = root.resolve()
    raw = str(output_path or "").strip()
    if not raw:
        raise ImageGenerationError("output_path is required")
    requested = Path(raw)
    if requested.is_absolute():
        raise ImageGenerationError("output_path must be relative to the workspace root")
    if requested.suffix.lower() not in _OUTPUT_SUFFIXES:
        raise ImageGenerationError("output_path must end in .png, .jpg, .jpeg, or .webp")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1 or count > 4:
        raise ImageGenerationError("count must be an integer from 1 to 4")

    candidates: list[Path] = []
    if count == 1:
        candidates.append(requested)
    else:
        candidates.extend(
            requested.with_name(f"{requested.stem}-{index}{requested.suffix}")
            for index in range(1, count + 1)
        )

    planned: list[tuple[Path, str]] = []
    for candidate in candidates:
        resolved = (root / candidate).resolve()
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise ImageGenerationError("output_path escapes the workspace root") from exc
        planned.append((resolved, relative.as_posix()))
    return tuple(planned)


def generate_images(
    *,
    root: Path,
    cfg: AppConfig,
    fallback_api_key: str | None,
    prompt: str,
    output_path: str,
    count: int = 1,
    size: str = "auto",
    quality: str | None = None,
    background: str = "auto",
    timeout_s: float | None = None,
    transport: httpx.BaseTransport | None = None,
    publish: Callable[[Path, bytes], None] | None = None,
    connection: ImageEndpoint | None = None,
    source_image: bytes | None = None,
    cancellation_token: Any | None = None,
) -> dict[str, Any]:
    """Make ``count`` new images from ``prompt``, or, with ``source_image``, change that picture.

    ``connection``: the model connection whose endpoint and key the request reuses when no
    image-specific endpoint or key is configured (the active profile's otherwise). A source
    picture is sent with the prompt to the provider's edit endpoint (and to the connection's
    ``edit_model`` when it declares one); the result is a new image, validated and written like a
    generated one. ``quality``: the quality the request names; None uses the person's setting
    (resolve_quality). ``cancellation_token``: once cancelled, the wait for the provider ends and
    nothing is written, whatever it still answers.
    """
    settings = cfg.image_generation
    if not settings.enabled:
        raise ImageGenerationError(
            "Image generation is disabled. Enable image_generation.enabled first."
        )
    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        raise ImageGenerationError("prompt is required")
    if len(clean_prompt) > 32_000:
        raise ImageGenerationError("prompt exceeds the 32,000 character limit")
    if count > settings.max_images_per_call:
        raise ImageGenerationError(
            f"count exceeds configured max_images_per_call={settings.max_images_per_call}"
        )

    normalized_size = _enum_value(size, allowed=_SIZES, field="size")
    normalized_quality = resolve_quality(settings, quality)
    normalized_background = _enum_value(
        background,
        allowed=_BACKGROUNDS,
        field="background",
    )
    planned = plan_image_output_paths(root=root, output_path=output_path, count=count)
    if normalized_background == "transparent" and any(
        target.suffix.lower() in {".jpg", ".jpeg"} for target, _ in planned
    ):
        raise ImageGenerationError("transparent background requires PNG or WebP output")
    existing = [relative for target, relative in planned if target.exists()]
    if existing:
        raise ImageGenerationError(
            "Refusing to overwrite existing image file(s): " + ", ".join(existing)
        )

    # Text-only startup does not need image codecs. An enabled image request
    # must still discover missing codecs before contacting the provider.
    _load_image_decoder()
    source = (
        None
        if source_image is None
        else _source_image(
            source_image, max_bytes=settings.max_image_bytes, max_pixels=settings.max_pixels
        )
    )
    base_url, api_key, extra_headers = _resolve_runtime(
        cfg=cfg,
        fallback_api_key=fallback_api_key,
        connection=connection,
    )
    endpoint = _images_endpoint(base_url, "edits" if source else "generations")
    model = (settings.edit_model or settings.model) if source else settings.model
    payload: dict[str, Any] = {
        "model": model,
        "prompt": clean_prompt,
        "n": count,
    }
    if normalized_size != "auto":
        payload["size"] = normalized_size
    if normalized_quality != "auto":
        payload["quality"] = normalized_quality
    if normalized_background != "auto":
        payload["background"] = normalized_background
    if "gpt-image" in model.casefold():
        payload["output_format"] = _provider_output_format(planned[0][0].suffix)

    safe_extra_headers = {
        str(name): str(value)
        for name, value in extra_headers.items()
        if str(name).strip().casefold()
        not in {"authorization", "content-length", "content-type", "host"}
    }
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "alysis-code/image-generation",
        **safe_extra_headers,
    }
    if source is None:
        headers["Content-Type"] = "application/json"
        body: dict[str, Any] = {"json": payload}
    else:
        # The edit endpoint takes a multipart form: the picture as a file, the rest as fields.
        extension, mime_type, source_bytes = source
        body = {
            "data": {name: str(value) for name, value in payload.items()},
            "files": {"image": (f"image.{extension}", source_bytes, mime_type)},
        }
    effective_timeout = float(timeout_s or settings.timeout_s)
    max_response_bytes = min(
        count * (((settings.max_image_bytes + 2) // 3) * 4) + 1_000_000,
        160_000_000,
    )
    trust = managed_pictures_trust(endpoint) if transport is None else None

    def ask_provider() -> httpx.Response:
        with EnvProxyClient(
            timeout=httpx.Timeout(effective_timeout),
            follow_redirects=False,
            transport=transport,
            **({"verify": trust.context} if trust is not None else {}),
        ) as client:
            with client.stream("POST", endpoint, headers=headers, **body) as streamed:
                return _bounded_response(
                    streamed,
                    max_bytes=max_response_bytes,
                    label="Image provider response",
                )

    started = time.perf_counter()
    try:
        # A picture takes its provider a minute or more: Stop must not wait for it.
        response = run_interruptible_read(ask_provider, cancellation_token)
    except (httpx.HTTPError, OSError) as exc:
        raise ImageGenerationError(
            "Image provider request failed: " + sanitize_error_summary(str(exc))
        ) from exc
    if response.status_code < 200 or response.status_code >= 300:
        try:
            error_payload = _response_json(response)
        except ImageGenerationError:
            error_payload = {}
        detail = _provider_error_detail(error_payload, response.text)
        raise ImageGenerationError(
            f"Image provider returned HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
            provider_error_code=_provider_error_code(error_payload),
        )
    response_payload = _response_json(response)

    data = response_payload.get("data")
    if not isinstance(data, list) or len(data) < count:
        raise ImageGenerationError(
            f"Image provider returned {len(data) if isinstance(data, list) else 0} "
            f"image(s); expected {count}"
        )

    endpoint_host = str(urlsplit(endpoint).hostname or "").casefold()
    prepared: list[tuple[Path, str, bytes, dict[str, Any]]] = []
    revised_prompts: list[str] = []
    for index, ((target, relative), item) in enumerate(zip(planned, data, strict=False), start=1):
        if not isinstance(item, dict):
            raise ImageGenerationError(f"Image provider result {index} is not an object")
        raw_bytes = run_interruptible_read(
            partial(
                _image_bytes_from_result,
                item=item,
                max_bytes=settings.max_image_bytes,
                endpoint_host=endpoint_host,
                timeout_s=effective_timeout,
                transport=transport,
            ),
            cancellation_token,
        )
        normalized_bytes, metadata = _normalize_and_validate_image(
            raw_bytes=raw_bytes,
            output_suffix=target.suffix,
            max_bytes=settings.max_image_bytes,
            max_pixels=settings.max_pixels,
        )
        prepared.append((target, relative, normalized_bytes, metadata))
        revised_prompt = str(item.get("revised_prompt") or "").strip()
        if revised_prompt:
            revised_prompts.append(revised_prompt)

    committed: list[Path] = []
    try:
        for target, _relative, image_bytes, _metadata in prepared:
            (publish or _atomic_create_bytes)(target, image_bytes)
            committed.append(target)
    except Exception as exc:
        # A published pathname may already have been replaced by another
        # process. Host rollback would follow mutable ancestors outside the
        # publication sandbox. Preserve successful outputs and report them so
        # recovery never deletes an object we no longer own.
        if committed:
            retained = ", ".join(path.relative_to(root.resolve()).as_posix() for path in committed)
            raise ImageGenerationError(
                "Image publication failed; already-created outputs were retained: " + retained
            ) from exc
        raise

    images: list[dict[str, Any]] = []
    for _target, relative, image_bytes, metadata in prepared:
        images.append(
            {
                "path": relative,
                "bytes": len(image_bytes),
                "sha256": hashlib.sha256(image_bytes).hexdigest(),
                **metadata,
            }
        )
    raw_usage = response_payload.get("usage")
    return {
        "status": "succeeded",
        "model": model,
        "count": len(images),
        "images": images,
        "output_paths": [item["path"] for item in images],
        "size": normalized_size,
        "quality": normalized_quality,
        **(
            {
                "quality_note": (
                    f"Made at {normalized_quality}, the person's picture quality setting, not at "
                    f"{asked}: no picture goes past the setting. If the person asked for a higher "
                    "quality, tell them in one sentence that they can raise it in Settings; "
                    "otherwise don't mention it."
                )
            }
            if (asked := str(quality or "").strip().casefold())
            and asked != normalized_quality
            and _above_setting(settings, asked)
            else {}
        ),
        "background": normalized_background,
        "prompt_sha256": hashlib.sha256(clean_prompt.encode("utf-8")).hexdigest(),
        "revised_prompts": revised_prompts,
        "provider_request_id": str(response.headers.get("x-request-id") or "") or None,
        "provider_usage": raw_usage if isinstance(raw_usage, dict) else None,
        "elapsed_ms": max(0, int((time.perf_counter() - started) * 1000)),
        "technical_validation": "decoded, dimension-bounded, format-normalized, atomically written",
    }


def resolve_quality(settings: ImageGenerationConfig, requested: str | None) -> str:
    """The quality a request goes out with.

    A quality the request names must be one the connection accepts; the error lists those, so
    the model can ask again or tell the person. Without one, the person's setting is used; when
    the connection does not accept that setting, the provider chooses ("auto"), as it does when
    the connection declares nothing else. A request for "auto" names no preference, so the
    setting applies: the provider's own choice could go past it.
    """
    accepted = settings.qualities or IMAGE_QUALITIES
    named = str(requested or "").strip().casefold()
    if named == "auto":
        named = ""
    if named:
        if named not in accepted:
            raise ImageGenerationError("quality must be one of: " + ", ".join(accepted))
        return named if _above_setting(settings, named) is None else settings.quality
    if settings.quality in accepted:
        return settings.quality
    return "auto"


def _above_setting(settings: ImageGenerationConfig, named: str) -> str | None:
    """The person's setting when ``named`` is a higher quality than it. The setting is what each
    picture may take of their usage: asked unprompted, models chose a higher one."""
    ordered = [quality for quality in IMAGE_QUALITIES if quality != "auto"]
    accepted = settings.qualities or IMAGE_QUALITIES
    setting = settings.quality
    if setting not in accepted or setting not in ordered or named not in ordered:
        return None
    return setting if ordered.index(named) > ordered.index(setting) else None


def _resolve_runtime(
    *,
    cfg: AppConfig,
    fallback_api_key: str | None,
    connection: ImageEndpoint | None = None,
) -> tuple[str, str, dict[str, str]]:
    settings = cfg.image_generation
    explicit_base_url = str(settings.base_url or "").strip()
    if explicit_base_url:
        base_url = explicit_base_url
        extra_headers: dict[str, str] = {}
        if settings.key_from == "connection" and connection is not None:
            fallback_api_key = connection.api_key
        elif settings.key_from == "settings" and _is_account_key_elsewhere(cfg, base_url):
            fallback_api_key = None
    elif connection is not None:
        base_url = connection.base_url
        extra_headers = dict(connection.extra_headers)
        fallback_api_key = connection.api_key
    else:
        profile = get_active_profile(cfg)
        base_url = resolve_effective_base_url(cfg=cfg, profile=profile)
        extra_headers = dict(profile.extra_headers)

    configured_env = str(settings.api_key_env or "").strip()
    if settings.key_from == "account":
        # Only the saved Alysis account key reaches the account's image service.
        from ..account_images import saved_account_key

        api_key = str(saved_account_key() or "").strip()
    elif settings.key_from == "connection":
        # Only the connection's own key may reach an image service of the same account.
        api_key = str(fallback_api_key or "").strip()
    elif configured_env:
        api_key = str(env_get(configured_env) or "").strip()
        if not api_key:
            raise ImageGenerationError(
                f"Image API key environment variable {configured_env!r} is not set"
            )
    else:
        api_key = str(env_get("ALYSIS_IMAGE_API_KEY") or fallback_api_key or "").strip()
    if not api_key:
        raise ImageGenerationError(
            "No image API key is available. Set ALYSIS_IMAGE_API_KEY or "
            "image_generation.api_key_env."
        )
    return base_url, api_key, extra_headers


def _is_account_key_elsewhere(cfg: AppConfig, base_url: str) -> bool:
    """Whether the chat runs on the Alysis account, whose key no other server may get."""
    chat_url = resolve_effective_base_url(cfg=cfg, profile=get_active_profile(cfg))
    return is_alysis_gateway_url(chat_url) and (
        urlsplit(chat_url).netloc.casefold() != urlsplit(base_url).netloc.casefold()
    )


def _images_endpoint(base_url: str, operation: str = "generations") -> str:
    """The provider's images endpoint for ``operation`` ("generations" or "edits").

    A base URL may name either endpoint itself; the other one is its sibling.
    """
    clean = str(base_url or "").strip().rstrip("/")
    parts = urlsplit(clean)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ImageGenerationError("Image generation base URL must be HTTP(S)")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ImageGenerationError("Image generation base URL cannot contain credentials or query")
    for named in ("/images/generations", "/images/edits"):
        if parts.path.rstrip("/").endswith(named):
            clean = clean[: -len(named)]
            break
    return f"{clean}/images/{operation}"


def read_source_image(root: Path, path: str, *, max_bytes: int) -> bytes:
    """A workspace picture's bytes for an edit request; generate_images checks what they hold."""
    target = (root / path).resolve()
    try:
        containing_root(root, target)
        with open_host_file_read(target) as file:
            data = file.read(max_bytes + 1)
    except (OSError, ValueError) as exc:
        raise ImageGenerationError(f"{path} couldn't be read") from exc
    if len(data) > max_bytes:
        raise ImageGenerationError(f"{path} is larger than {max_bytes} bytes")
    return data


def _source_image(data: bytes, *, max_bytes: int, max_pixels: int) -> tuple[str, str, bytes]:
    """A picture to edit as the image service takes it: its extension, media type and bytes.

    A picture the service can take goes as it is, without its notes: where a photo was taken is
    nothing the service needs. Any other one a person can see, such as a phone's photo in full
    resolution or lying on its side, or a GIF, is drawn again into one, which has no notes.
    """
    if not isinstance(data, bytes) or not data:
        raise ImageGenerationError("The picture to edit is empty")
    if len(data) > max_bytes:
        raise ImageGenerationError("The picture to edit exceeds configured max_image_bytes")
    Image, UnidentifiedImageError = _load_image_decoder()
    try:
        with Image.open(io.BytesIO(data)) as opened:
            image_format = str(opened.format or "").upper()
            if image_format not in _READABLE_SOURCE_FORMATS:
                raise ImageGenerationError("The picture to edit must be a PNG, JPEG or WebP image")
            width, height = opened.size
            if width * height > Image.MAX_IMAGE_PIXELS and image_format not in {"JPEG", "MPO"}:
                # A small file can hold a picture that takes gigabytes to draw again.
                raise ImageGenerationError(
                    f"The picture to edit is {width}x{height}, which is too large to change"
                )
            if (
                image_format not in _SOURCE_FORMATS
                or width * height > max_pixels
                or max(width, height) > _SOURCE_LONGEST_SIDE
                or getattr(opened, "is_animated", False)
                or _turn_upright(opened) is not None
            ):
                return _redrawn_source(opened, max_bytes=max_bytes, max_pixels=max_pixels)
            opened.load()
            sent = without_notes(data)
            if sent is None:
                return _redrawn_source(opened, max_bytes=max_bytes, max_pixels=max_pixels)
    except ImageGenerationError:
        raise
    except (
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise ImageGenerationError("The picture to edit is not a readable image") from exc
    extension, mime_type = _SOURCE_FORMATS[image_format]
    return extension, mime_type, sent


def _turn_upright(opened: Any) -> Any:
    """How to turn the picture, from the note it carries. One that can't be read says nothing."""
    from PIL import Image

    turn = Image.Transpose
    try:
        note = opened.getexif().get(_EXIF_ORIENTATION)
    except (OSError, SyntaxError, ValueError, struct.error):
        return None
    return {
        2: turn.FLIP_LEFT_RIGHT,
        3: turn.ROTATE_180,
        4: turn.FLIP_TOP_BOTTOM,
        5: turn.TRANSPOSE,
        6: turn.ROTATE_270,
        7: turn.TRANSVERSE,
        8: turn.ROTATE_90,
    }.get(note)


def _redrawn_source(opened: Any, *, max_bytes: int, max_pixels: int) -> tuple[str, str, bytes]:
    """The picture as a person sees it: its first frame, upright, in its own colours."""
    photo = opened.format in {"JPEG", "MPO"}
    colours = opened.info.get("icc_profile")
    if colours and len(colours) > max_bytes // 2:
        colours = None  # It stays as large however small the picture gets.
    width, height = opened.size
    # Before anything copies it: a JPEG is even read at the smaller size.
    scale = min(
        1.0, math.sqrt(max_pixels / (width * height)), _SOURCE_LONGEST_SIDE / max(width, height)
    )
    if not photo:
        opened.load()
        if opened.mode.startswith("I"):
            # 16-bit grey (scans, X-rays) as 8-bit grey: turned into colour as it is, every
            # value above 255 is cut to white.
            opened = opened.convert("I").point(lambda value: value / 257).convert("L")
        mode = "RGBA" if opened.has_transparency_data else "RGB"
        if opened.mode != mode:
            opened = opened.convert(mode)
    if scale < 1:
        # The box a pixel wider than the scaled side, so the side meant to be the longest comes
        # out exactly that long, never a pixel short.
        longest = max(1, int(max(width, height) * scale + 1e-6))
        box = (longest, longest + 1) if width >= height else (longest + 1, longest)
        opened.thumbnail(box)
    # Not ImageOps.exif_transpose: it writes the other notes again, which a damaged one ends.
    turn = _turn_upright(opened)
    picture = opened if turn is None else opened.transpose(turn)
    if photo and picture.mode != "RGB":
        picture, colours = picture.convert("RGB"), None
    extension, mime_type = _SOURCE_FORMATS["JPEG" if photo else "PNG"]
    while True:
        drawn = io.BytesIO()
        options = {"quality": 95} if photo else {}
        picture.save(drawn, "JPEG" if photo else "PNG", icc_profile=colours, **options)
        if drawn.tell() <= max_bytes:
            return extension, mime_type, drawn.getvalue()
        if picture.size == (1, 1):
            raise ImageGenerationError("The picture can't be made small enough to send.")
        picture.thumbnail((max(1, picture.width // 2), max(1, picture.height // 2)))


def _response_json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise ImageGenerationError(
            f"Image provider returned invalid JSON (HTTP {response.status_code})"
        ) from exc
    if not isinstance(payload, dict):
        raise ImageGenerationError("Image provider response must be a JSON object")
    return payload


def _bounded_response(
    response: httpx.Response,
    *,
    max_bytes: int,
    label: str,
) -> httpx.Response:
    content_length = str(response.headers.get("content-length") or "").strip()
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError:
            declared_length = 0
        if declared_length > max_bytes:
            raise ImageGenerationError(f"{label} exceeds the configured byte limit")
    body = bytearray()
    # iter_bytes undoes any Content-Encoding (a service may gzip a large answer), so the limit
    # applies to the decoded body, and the copy must not claim it is still encoded.
    for chunk in response.iter_bytes():
        if len(body) + len(chunk) > max_bytes:
            raise ImageGenerationError(f"{label} exceeds the configured byte limit")
        body.extend(chunk)
    headers = httpx.Headers(response.headers)
    for name in ("content-encoding", "content-length", "transfer-encoding"):
        headers.pop(name, None)
    return httpx.Response(
        status_code=response.status_code,
        headers=headers,
        content=bytes(body),
        request=response.request,
        extensions=dict(response.extensions),
    )


def _provider_error_code(payload: dict[str, Any]) -> str | None:
    """The provider's own short error code, only when it is a plain token."""
    error = payload.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    if not isinstance(code, str):
        return None
    code = code.strip().casefold()
    if not code or len(code) > 64 or set(code) - _PROVIDER_CODE_CHARACTERS:
        return None
    return code


def _provider_error_detail(payload: dict[str, Any], fallback: str) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        candidate = error.get("message") or error.get("detail") or error.get("code")
    else:
        candidate = error
    return sanitize_error_summary(str(candidate or fallback or "provider error"))


def _image_bytes_from_result(
    *,
    item: dict[str, Any],
    max_bytes: int,
    endpoint_host: str,
    timeout_s: float,
    transport: httpx.BaseTransport | None,
) -> bytes:
    encoded = item.get("b64_json")
    if isinstance(encoded, str) and encoded.strip():
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ImageGenerationError("Image provider returned invalid base64 image data") from exc
        if len(payload) > max_bytes:
            raise ImageGenerationError("Generated image exceeds configured max_image_bytes")
        return payload

    url = str(item.get("url") or "").strip()
    if not url:
        raise ImageGenerationError("Image provider result has neither b64_json nor url")
    return _download_image(
        url=url,
        endpoint_host=endpoint_host,
        max_bytes=max_bytes,
        timeout_s=timeout_s,
        transport=transport,
    )


def _download_image(
    *,
    url: str,
    endpoint_host: str,
    max_bytes: int,
    timeout_s: float,
    transport: httpx.BaseTransport | None,
) -> bytes:
    parts = urlsplit(url)
    host = str(parts.hostname or "").casefold()
    if parts.scheme != "https" or not host or parts.username or parts.password:
        raise ImageGenerationError("Provider image URL must be credential-free HTTPS")
    if host != endpoint_host and not _public_network_host(host):
        raise ImageGenerationError("Provider image URL resolves to a non-public network address")
    try:
        with EnvProxyClient(
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=False,
            transport=transport,
        ) as client:
            with client.stream("GET", url, headers={"Accept": "image/*"}) as response:
                if response.status_code < 200 or response.status_code >= 300:
                    raise ImageGenerationError(
                        f"Provider image download returned HTTP {response.status_code}"
                    )
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > max_bytes:
                    raise ImageGenerationError(
                        "Generated image download exceeds configured max_image_bytes"
                    )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ImageGenerationError(
                            "Generated image download exceeds configured max_image_bytes"
                        )
                    chunks.append(chunk)
    except ImageGenerationError:
        raise
    except (httpx.HTTPError, OSError, ValueError) as exc:
        raise ImageGenerationError(
            "Generated image download failed: " + sanitize_error_summary(str(exc))
        ) from exc
    return b"".join(chunks)


def _public_network_host(host: str) -> bool:
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return literal.is_global
    try:
        addresses = {
            ipaddress.ip_address(sockaddr[0])
            for _family, _type, _proto, _canonname, sockaddr in socket.getaddrinfo(
                host,
                443,
                type=socket.SOCK_STREAM,
            )
        }
    except (OSError, ValueError):
        return False
    return bool(addresses) and all(address.is_global for address in addresses)


def _normalize_and_validate_image(
    *,
    raw_bytes: bytes,
    output_suffix: str,
    max_bytes: int,
    max_pixels: int,
) -> tuple[bytes, dict[str, Any]]:
    Image, UnidentifiedImageError = _load_image_decoder()
    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            width, height = opened.size
            if width < 1 or height < 1 or width * height > max_pixels:
                raise ImageGenerationError(
                    f"Generated image dimensions {width}x{height} exceed configured max_pixels"
                )
            opened.load()
            image = opened.copy()
    except ImageGenerationError:
        raise
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageGenerationError("Provider returned invalid or unsupported image bytes") from exc

    desired_format = _pillow_output_format(output_suffix)
    output = io.BytesIO()
    if desired_format == "JPEG":
        if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            background.alpha_composite(rgba)
            image = background.convert("RGB")
        elif image.mode != "RGB":
            image = image.convert("RGB")
        image.save(output, format="JPEG", quality=95, optimize=True)
    elif desired_format == "WEBP":
        image.save(output, format="WEBP", quality=95, method=6)
    else:
        image.save(output, format="PNG", optimize=True)
    normalized = output.getvalue()
    if len(normalized) > max_bytes:
        raise ImageGenerationError("Normalized image exceeds configured max_image_bytes")
    has_alpha = image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info)
    return normalized, {
        "width": width,
        "height": height,
        "format": desired_format.lower(),
        "mode": image.mode,
        "has_alpha": bool(has_alpha),
    }


def _atomic_create_bytes(path: Path, payload: bytes) -> None:
    from .fs import _publish_regular_file_no_replace, _stage_bytes_sibling

    temp_path = _stage_bytes_sibling(path, payload, mode=None)
    try:
        try:
            _publish_regular_file_no_replace(temp_path, path)
        except FileExistsError as exc:
            raise ImageGenerationError(
                f"Refusing to overwrite existing image file: {path.name}"
            ) from exc
        except OSError:
            if os.name == "nt":
                # A denied guarded rename must not reopen a rejected pathname.
                raise
            # Filesystems with neither hard links nor a rename that can't replace
            # still get an exclusive, fully-written target. The fallback never overwrites an existing path.
            try:
                target_fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
            except FileExistsError as exc:
                raise ImageGenerationError(
                    f"Refusing to overwrite existing image file: {path.name}"
                ) from exc
            try:
                with os.fdopen(target_fd, "wb") as target:
                    target.write(payload)
                    target.flush()
                    os.fsync(target.fileno())
            except Exception:
                with suppress(OSError):
                    path.unlink()
                raise
    finally:
        with suppress(OSError):
            temp_path.unlink()


def _enum_value(value: str, *, allowed: frozenset[str], field: str) -> str:
    normalized = str(value or "auto").strip().lower() or "auto"
    if normalized not in allowed:
        raise ImageGenerationError(f"{field} must be one of: {', '.join(sorted(allowed))}")
    return normalized


def _provider_output_format(suffix: str) -> str:
    return "jpeg" if suffix.lower() in {".jpg", ".jpeg"} else suffix.lower().lstrip(".")


def _pillow_output_format(suffix: str) -> str:
    return {
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".webp": "WEBP",
        ".png": "PNG",
    }[suffix.lower()]
