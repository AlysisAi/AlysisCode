"""Local preflight for the hosted Chat Completions envelope.

Keep these bounds in sync with the hosted API admission contract. They measure
gateway admission pressure, not actual token usage or billable tokens.
"""

from __future__ import annotations

import base64
import json
import struct
from typing import Any

from ..model_registry import (
    catalog_model_capabilities,
    catalog_model_for_provider,
    catalog_openai_compat_option,
)
from .types import LLMError

MAX_BODY_BYTES = 8 * 1024 * 1024
_MAX_IMAGE_BYTES = 4 * 1024 * 1024
# Retain the previous estimate when the gateway substitutes a description or
# when we cannot measure a part. The gateway still validates every attachment.
_UNMEASURED_IMAGE_ALLOWANCE = 1280
_DEFAULT_INPUT_BOUND_LIMIT = 1_048_576
_CONTROL_FIELDS = (
    "thinking",
    "reasoning_effort",
    "temperature",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "stop",
    "response_format",
    "tool_choice",
    "logprobs",
    "top_logprobs",
)


def _json_bytes(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    )


def _admission_model(payload: dict[str, Any]) -> str | None:
    model = payload.get("model")
    if not isinstance(model, str):
        return None
    # This projection is local. The gateway still receives the configured model ID.
    return catalog_model_for_provider(model, "alysis") or model


def _image_dimensions(url: Any) -> tuple[int, int] | None:
    """Read only the inline header used for Chat admission. Never fetch or render."""
    if not isinstance(url, str) or len(url) > ((_MAX_IMAGE_BYTES + 2) // 3) * 4 + 64:
        return None
    header, _, encoded = url.partition(",")
    if header not in {"data:image/png;base64", "data:image/gif;base64", "data:image/jpeg;base64"}:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    if len(data) > _MAX_IMAGE_BYTES:
        return None
    if header == "data:image/png;base64":
        if len(data) >= 33 and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
            return struct.unpack_from(">II", data, 16)
    elif header == "data:image/gif;base64":
        if len(data) >= 14 and data.startswith((b"GIF87a", b"GIF89a")):
            return struct.unpack_from("<HH", data, 6)
    elif data.startswith(b"\xff\xd8"):
        # JPEG frame dimensions follow a variable number of metadata segments.
        pos = 2
        while pos + 3 < len(data) and data[pos] == 0xFF:
            while pos < len(data) and data[pos] == 0xFF:
                pos += 1
            if pos + 3 > len(data):
                break
            marker = data[pos]
            pos += 1
            if marker in (0xDA, 0xD9):
                break
            if marker == 0x01 or 0xD0 <= marker <= 0xD7:
                continue
            length = struct.unpack_from(">H", data, pos)[0]
            if length < 2 or pos + length > len(data):
                break
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                if length < 8:
                    break
                height, width = struct.unpack_from(">HH", data, pos + 3)
                return width, height
            pos += length
    return None


def _image_allowance(part: dict[str, Any], model: str | None) -> int:
    image = part.get("image_url")
    if part.get("type") != "image_url" or not isinstance(image, dict):
        return _UNMEASURED_IMAGE_ALLOWANCE
    # Assisted models receive generated text, whose length is unknown here.
    if catalog_model_capabilities(model or "", "alysis").get("image_input") in ("assisted", "none"):
        return _UNMEASURED_IMAGE_ALLOWANCE
    size = _image_dimensions(image.get("url"))
    if size is None:
        return _UNMEASURED_IMAGE_ALLOWANCE
    width, height = size
    if not (1 <= width <= 8192 and 1 <= height <= 8192 and width * height <= 32_000_000):
        return _UNMEASURED_IMAGE_ALLOWANCE
    return 4096 + ((width + 7) // 8) * ((height + 7) // 8)


def hosted_chat_input_bound(payload: dict[str, Any]) -> int:
    return _hosted_chat_input_bound(payload, _admission_model(payload))


def _hosted_chat_input_bound(payload: dict[str, Any], model: str | None) -> int:
    image_allowance = 0
    messages = []
    for raw in payload.get("messages", []):
        message = {
            key: raw[key]
            for key in (
                "role",
                "content",
                "name",
                "tool_call_id",
                "reasoning_content",
                "prefix",
                "tool_calls",
            )
            if key in raw
        }
        if isinstance(message.get("content"), list):
            content = []
            for part in message["content"]:
                if not isinstance(part, dict):
                    content.append(part)
                elif part.get("type") == "text":
                    content.append({"type": "text", "text": part["text"]})
                elif part.get("type") == "thinking" and message.get("role") == "assistant":
                    # The gateway counts the complete replay, including the opaque signature.
                    content.append(part)
                else:
                    image_allowance += _image_allowance(part, model)
                    content.append({"type": "text", "text": "[image]"})
            message["content"] = content
        messages.append(message)
    wire_model = payload.get("model")
    # Only the gateway's explicitly migrated IDs get a shorter model name in
    # its estimated body. Other catalog aliases inherit limits and keep their bytes.
    admission_model = catalog_openai_compat_option(
        wire_model if isinstance(wire_model, str) else None,
        "alysis",
        "hosted_admission_model",
        allow_aliases=False,
    )
    body = {
        "model": admission_model if isinstance(admission_model, str) else wire_model,
        "messages": messages,
        "max_tokens": payload.get("max_tokens", payload.get("max_completion_tokens", 8192)),
        "stream": payload.get("stream") is True,
    }
    for key in (*_CONTROL_FIELDS, "tools"):
        if key in payload:
            body[key] = payload[key]
    if body["stream"]:
        body["stream_options"] = {"include_usage": True}
    if catalog_openai_compat_option(model, "alysis", "hosted_preserved_thinking_envelope") is True:
        body["thinking"] = {"type": "enabled", "clear_thinking": False}
        body["reasoning_effort"] = payload.get("reasoning_effort", "max")
        if body["stream"]:
            body["tool_stream"] = True
    return (
        _json_bytes(body) * 2
        + 4096
        + len(messages) * 256
        + len(body.get("tools", [])) * 1024
        + image_allowance
    )


def _input_limit(model: str | None) -> int:
    limit = catalog_openai_compat_option(model, "alysis", "hosted_input_bound_limit")
    return limit if type(limit) is int and limit > 1 else _DEFAULT_INPUT_BOUND_LIMIT


def hosted_chat_capacity_ratio(payload: dict[str, Any], *, headroom: int = 0) -> float:
    model = _admission_model(payload)
    return max(
        (_hosted_chat_input_bound(payload, model) + headroom) / (_input_limit(model) - 1),
        (_json_bytes(payload) + headroom) / MAX_BODY_BYTES,
        len(payload.get("messages", [])) / 2048,
    )


def validate_hosted_chat_capacity(payload: dict[str, Any]) -> None:
    if _json_bytes(payload) > MAX_BODY_BYTES:
        code, status, message = (
            "hosted_request_too_large",
            413,
            "Hosted request body exceeds 8 MiB. Reduce attachments or conversation size.",
        )
    else:
        model = _admission_model(payload)
        if len(payload.get("messages", [])) <= 2048 and _hosted_chat_input_bound(
            payload, model
        ) < _input_limit(model):
            return
        code, status, message = (
            "context_length_exceeded",
            400,
            "Hosted context limit exceeded. Compact the conversation or start a new session.",
        )
    error = LLMError(
        f"LLM error {status}: " + json.dumps({"error": {"code": code, "message": message}})
    )
    error.provider_response_code = code
    raise error
