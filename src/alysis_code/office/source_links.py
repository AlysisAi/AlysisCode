"""External addresses which can be carried between supplied sources and deliverables."""

from urllib.parse import urlsplit

MAX_URL = 8192


def source_url(address: object, anchor: str = "") -> str | None:
    if not isinstance(address, str) or not address or len(address) + len(anchor) > MAX_URL:
        return None
    url = f"{address}#{anchor}" if anchor and "#" not in address else address
    if any(
        ch.isspace()
        or ord(ch) < 32
        or ord(ch) == 127
        or ch == "\\"
        or 0xD800 <= ord(ch) <= 0xDFFF
        or ord(ch) in (0xFFFE, 0xFFFF)
        for ch in url
    ):
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ("http", "https") and parsed.hostname and parsed.username is None:
            _ = parsed.port  # also rejects malformed or out-of-range ports
            return url
        if parsed.scheme == "mailto" and not parsed.netloc and "@" in parsed.path:
            return url
    except ValueError:
        pass
    return None
