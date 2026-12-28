"""Opt-in local copies of the exact requests prepared for model providers.

Set ``ALYSIS_CAPTURE_REQUESTS`` to a folder to append every prepared provider
request, after provider adaptation and immediately before it is sent, to a JSON
Lines file in that folder (one file per process). This shows the final prompt a
model receives on every surface (Work, Code, owls, helper calls) without
changing what is sent.

Nothing is written unless the variable is set. The copies contain conversation
content, so they are created for the current user only, credential-like strings
are masked with the same redactor the logs use, and inline image or file data is
replaced by its size. A failed write never affects the request: it is logged
once per process and capture continues to be attempted.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..logging_redaction import default_redactor

CAPTURE_ENV = "ALYSIS_CAPTURE_REQUESTS"
CAPTURE_SCHEMA_VERSION = 1

_LOGGER = logging.getLogger(__name__)
_WRITE_LOCK = threading.Lock()
_warned_paths: set[str] = set()

# Inline binary payloads are replaced, never copied: they add size without
# showing anything about the prompt.
_DATA_URL_PREFIX = "data:"
_BINARY_FIELDS = frozenset({"data", "bytes", "file_data", "image_data", "inline_data"})
_MIN_BINARY_CHARS = 512


def capture_folder() -> Path | None:
    """Return the configured capture folder, or None when capture is off."""
    raw = os.environ.get(CAPTURE_ENV, "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _binary_marker(value: str) -> str:
    return f"[inline data omitted: {len(value)} characters]"


def _looks_inline_binary(key: str | None, value: str) -> bool:
    if value.startswith(_DATA_URL_PREFIX) and ";base64," in value[:200]:
        return True
    return key in _BINARY_FIELDS and len(value) >= _MIN_BINARY_CHARS and " " not in value[:200]


def _redacted(value: Any, *, key: str | None = None) -> Any:
    if isinstance(value, str):
        if _looks_inline_binary(key, value):
            return _binary_marker(value)
        return default_redactor().redact(value)
    if isinstance(value, Mapping):
        return {str(k): _redacted(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redacted(item, key=key) for item in value]
    return value


def _open_private_append(path: Path) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags, 0o600)


def _warn_once(path: Path, error: BaseException) -> None:
    key = str(path)
    if key in _warned_paths:
        return
    _warned_paths.add(key)
    _LOGGER.warning("Could not save a copy of a model request in %s: %s", path, error)


def record_provider_request(
    protocol: str, payload: Mapping[str, Any], *, model: str | None = None
) -> None:
    """Append one prepared provider request when request capture is on.

    ``model`` names the requested model when the payload does not carry it
    (for example when the provider takes it from the request URL).
    """
    folder = capture_folder()
    if folder is None or not isinstance(payload, Mapping):
        return
    path = folder / f"requests-{os.getpid()}.jsonl"
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {
            "schema_version": CAPTURE_SCHEMA_VERSION,
            "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "process": os.getpid(),
            "protocol": str(protocol or "unknown"),
            "model": model
            or (payload.get("model") if isinstance(payload.get("model"), str) else None),
            "payload": _redacted(payload),
        }
        line = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with _WRITE_LOCK:
            descriptor = _open_private_append(path)
            try:
                os.write(descriptor, line.encode("utf-8", errors="surrogatepass"))
            finally:
                os.close(descriptor)
    except (OSError, TypeError, ValueError) as error:
        _warn_once(path, error)
