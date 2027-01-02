"""Hide secrets in the messages of a chat and in the JSON written inside them."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from .ide.protocol import (
    REDACTED_VALUE,
    is_secret_name,
    redact_private_keys,
    secret_text_redactor,
)

_PICTURE_DATA = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/]+={0,2}")

# For a model that is sent to a stored copy: it must not take the mark for what a file says.
HIDDEN_IN_COPY = (
    f"Keys and passwords are hidden in that copy as {REDACTED_VALUE}. Never write "
    f"{REDACTED_VALUE} into a file in their place."
)


def redact_message(
    value: Any, redact: Callable[[str], str] | None = None, *, by_name: bool = False
) -> Any:
    """``by_name`` also hides, in the JSON inside a message, what stands under a secret's name."""
    # One redactor for a whole conversation: each new one reads the environment again.
    redact = redact or secret_text_redactor()
    if isinstance(value, list):
        return [redact_message(item, redact, by_name=by_name) for item in value]
    if not isinstance(value, dict):
        # A picture's data holds no words. Reading it for secrets takes most of the time a chat
        # with many pictures needs to open, and one that happens to match would damage it.
        if not isinstance(value, str) or _PICTURE_DATA.fullmatch(value):
            return value
        return redact(value)
    clean = {str(key): redact_message(item, redact, by_name=by_name) for key, item in value.items()}
    # A tool's result and a tool call's arguments are JSON written as text.
    content, arguments = value.get("content"), value.get("arguments")
    if value.get("role") == "tool" and isinstance(content, str):
        clean["content"] = redact_json_text(content, redact, by_name=by_name)
    if isinstance(arguments, str) and arguments.strip():
        shown = redact_json_text(arguments, redact, by_name=by_name)
        # Providers refuse arguments that aren't JSON. Earlier versions could save such a call.
        clean["arguments"] = shown if _is_json(shown) else json.dumps({"_raw_arguments": shown})
    return clean


def redact_json_text(
    text: str, redact: Callable[[str], str] | None = None, *, by_name: bool = False
) -> str:
    """Hide secrets inside each value of a JSON text. In the text as a whole a secret ends at the
    next space, so hiding it there takes the quotes, line breaks and values after it too."""
    redact = redact or secret_text_redactor()
    if not _is_json(text):
        return redact(text)
    value = json.loads(text)
    clean = _redact_json_value(value, redact, by_name)
    # Written as tool results are, so that what is compared with one still finds it.
    shown = (
        text
        if clean == value
        else json.dumps(clean, ensure_ascii=text.isascii(), separators=(",", ":"))
    )
    # A search or a blame gives a file line by line, and a private key runs over many lines.
    return redact_private_keys(shown)


def _redact_json_value(value: Any, redact: Callable[[str], str], by_name: bool) -> Any:
    if isinstance(value, str):
        return value if _PICTURE_DATA.fullmatch(value) else redact(value)
    if isinstance(value, list):
        return [_redact_json_value(item, redact, by_name) for item in value]
    if isinstance(value, dict):
        return {
            redact(key): REDACTED_VALUE
            if by_name and isinstance(item, str) and item and is_secret_name(key)
            else _redact_json_value(item, redact, by_name)
            for key, item in value.items()
        }
    return value


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True
