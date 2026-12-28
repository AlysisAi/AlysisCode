from __future__ import annotations

import re

DEFAULT_REPLY_LANGUAGE = "English"
DEFAULT_REPLY_SCRIPT = "Latin"

_MAX_LANGUAGE_FIELD_CHARS = 80


def _normalize_model_text(raw: object, *, max_chars: int = _MAX_LANGUAGE_FIELD_CHARS) -> str:
    text = re.sub(r"\s+", " ", str(raw or "").strip())
    if not text:
        return ""
    return text[:max_chars]


def normalize_language_name(raw: object) -> str:
    return _normalize_model_text(raw)


def normalize_script_name(raw: object) -> str:
    return _normalize_model_text(raw)
