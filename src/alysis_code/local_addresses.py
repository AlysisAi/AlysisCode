"""The address on this computer that a running program names in its output."""

from __future__ import annotations

import re
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

# A program may color parts of its address, or wrap it in a terminal link.
_TERMINAL_SEQUENCE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-_]"
)
_LOCAL_ADDRESS_RE = re.compile(
    r"https?://(?:(?:[a-z\d-]+\.)*localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|\[::1?\])"
    r":\d{1,5}(?!\d)(?:[/?#][^\s\"'<>`，。；、）」]*)?",
    re.IGNORECASE,
)
_EVERY_INTERFACE = {"0.0.0.0", "::"}
_CONNECT_TIMEOUT_S = 0.3


def local_addresses(text: str) -> tuple[str, ...]:
    """Every http address of this computer in ``text``, in the form a browser opens."""
    if "://" not in text:
        return ()
    found: dict[str, None] = {}
    for match in _LOCAL_ADDRESS_RE.finditer(_TERMINAL_SEQUENCE_RE.sub("", text)):
        parts = urlsplit(match.group().rstrip(".,;:!)]}"))
        try:
            host, port = parts.hostname, parts.port
        except ValueError:
            continue
        if not host or not port:
            continue
        if host in _EVERY_INTERFACE:
            parts = parts._replace(netloc=f"localhost:{port}")
        found[parts.geturl()] = None
    return tuple(found)


def first_answering(addresses: Iterable[str]) -> str | None:
    """The first of ``addresses`` where something accepts connections now."""
    for address in addresses:
        parts = urlsplit(address)
        # A browser finds "app.localhost" on this computer; the system's name lookup may not.
        host = parts.hostname or ""
        if host.endswith(".localhost"):
            host = "localhost"
        try:
            socket.create_connection((host, parts.port or 0), timeout=_CONNECT_TIMEOUT_S).close()
        except OSError:
            continue
        return address
    return None
