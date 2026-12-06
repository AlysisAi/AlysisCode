"""Local preflight for the hosted Chat Completions envelope.

Keep these bounds in sync with the hosted API admission contract. They measure
gateway admission pressure, not actual token usage or billable tokens.
"""

from __future__ import annotations

import json
from typing import Any

from ..model_registry import catalog_model_for_provider, catalog_openai_compat_option
from .types import LLMError

MAX_BODY_BYTES = 8 * 1024 * 1024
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


def hosted_chat_input_bound(payload: dict[str, Any]) -> int:
    return _hosted_chat_input_bound(payload, _admission_model(payload))


def _hosted_chat_input_bound(payload: dict[str, Any], model: str | None) -> int:
    images = 0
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
                if part.get("type") == "text":
                    content.append({"type": "text", "text": part["text"]})
                else:
                    images += 1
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
        + images * 1280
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
    raise LLMError(
        f"LLM error {status}: " + json.dumps({"error": {"code": code, "message": message}})
    )
