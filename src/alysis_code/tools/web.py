from __future__ import annotations

import asyncio
import codecs
import ipaddress
import json
import re
import socket
import ssl
from collections.abc import Callable, Iterator
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from ..safety import SafeHttpError, safe_http_request
from ..safety.safe_http import address_checking_proxy, reached_address
from ..web_research import canonicalize_web_url_input, normalize_web_url, valid_web_host
from .http_timeout import build_http_timeout_budget, format_http_timeout_error


class WebFetchError(RuntimeError):
    """Raised for any web_fetch failure.

    ``recoverable=True`` marks failures the calling model can fix by adjusting its
    own tool arguments (input validation) or by picking a different source. The
    agent loop returns those to the model as plain errors instead of disabling
    web tools for the rest of the turn.

    ``remote_site_reason`` is a short user-facing phrase ("site requires
    sign-in") set when the failure is the remote site's doing rather than
    Alysis's or the local network's: it refused automated clients, stalled, or
    dropped the connection. Surfaces render these as neutral trace notices, not
    failures; the correct model response is to pick a different source, never to
    retry the same host. ``blocked_by_remote_site=True`` narrows that to explicit
    refusals — the server answered and said no (anti-bot/challenge pages, 401,
    403, 429, 451).

    ``site_unreached=True`` marks a site (``host``) whose name was found but that no connection
    could be made to. One such site can be gone or a network can be down; the turn tells them apart
    by what happened to its other pages. ``site_answered=True`` marks a page that could not be used
    although its site answered, which shows that the network is up.
    """

    def __init__(
        self,
        message: str,
        *,
        recoverable: bool = False,
        blocked_by_remote_site: bool = False,
        remote_site_reason: str = "",
        site_unreached: bool = False,
        host: str = "",
        site_answered: bool = False,
    ) -> None:
        super().__init__(message)
        self.recoverable = recoverable
        self.site_unreached = site_unreached
        self.host = host
        self.site_answered = site_answered
        self.blocked_by_remote_site = blocked_by_remote_site
        reason = str(remote_site_reason or "").strip()
        if blocked_by_remote_site and not reason:
            reason = _BOT_WALL_REASON
        self.remote_site_reason = reason


_DEFAULT_MAX_CHARS = 20_000
_MAX_MAX_CHARS = 50_000
_MAX_REDIRECTS = 5
_DEFAULT_TIMEOUT_SECONDS = 10.0
# A page that keeps arriving slowly is read for this long, then used as far as it came.
_TOTAL_TIMEOUT_SECONDS = 60.0
_MAX_RESPONSE_BYTES = 1_000_000
_REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
_HTML_CONTENT_TYPES = {"text/html", "application/xhtml+xml"}
_JSON_CONTENT_TYPES = {"application/json", "text/json"}
_XML_CONTENT_TYPES = {"application/xml", "text/xml"}
_EXTRA_TEXT_CONTENT_TYPES = {
    "application/javascript",
    "application/x-javascript",
    "application/ecmascript",
    "application/x-www-form-urlencoded",
    "application/x-yaml",
    "application/yaml",
    "application/toml",
}
_BLOCKED_IPV4_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("169.254.169.254/32"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_TEXT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "application/json;q=0.8,text/plain;q=0.8,*/*;q=0.5"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Elements whose text is never page text.
_UNREAD_TAGS = frozenset({"script", "style", "noscript", "template"})
# What a <head> may hold: any other element is the page itself, even without a </head>.
_HEAD_TAGS = frozenset({"title", "meta", "link", "base"}) | _UNREAD_TAGS
# Elements that stand on their own lines.
# These mark up words of a sentence, often a part of one, and leave its spacing alone. Others stay
# apart from their surroundings: "10<sup>6</sup>" is not 106, and a span is often a layout box.
_WORD_TAGS = frozenset(
    "a abbr b bdi bdo big cite code del dfn em font i ins kbd mark nobr q s samp strike strong tt "
    "u var wbr".split()
)
_BLOCK_TAGS = frozenset(
    "p div section article header footer aside nav h1 h2 h3 h4 h5 h6 li tr td th "
    "table blockquote ul ol dl dt dd hr figcaption main".split()
)
# Page furniture around the content: menus, banners, footers, side panels, search forms.
_LANDMARK_TAGS = frozenset({"nav", "header", "footer", "aside", "form"})
_MAIN_TAGS = frozenset({"main", "article"})
_MAIN_REGION_MIN_CHARS = 200
_MAX_LINKS = 80
_HTML_HINT_RE = re.compile(r"(?is)<!doctype\s+html|<html\b|<body\b|<head\b|<title\b")
_CHARSET_RE = re.compile(r"""charset\s*=\s*["']?([^\s;,"']+)""", re.IGNORECASE)
# Where a document names its own encoding, for servers that don't: an HTML meta element or an
# XML declaration, in the document's first bytes.
_DECLARATION_BYTES = 4096
_HTML_COMMENT_BYTES_RE = re.compile(rb"(?s)<!--.*?-->")
_META_CHARSET_RE = re.compile(rb"""(?i)<meta\s[^>]*?charset\s*=\s*["']?\s*([\w:.+-]+)""")
_XML_ENCODING_RE = re.compile(rb"""(?i)\A\s*<\?xml\s[^>]*?encoding\s*=\s*["']([\w:.+-]+)["']""")
_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
# On the web these labels mean the wider encoding that contains them, as the Encoding Standard
# lists them (https://encoding.spec.whatwg.org/#names-and-labels): pages use its extra
# characters under the older name. Names are as codecs.lookup() gives them, or the label itself
# where Python has no such codec.
_WEB_ENCODINGS = {
    "ascii": "cp1252",
    "iso8859-1": "cp1252",
    "iso8859-9": "cp1254",
    "iso8859-11": "cp874",
    "tis-620": "cp874",
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "x-gbk": "gb18030",
    "shift_jis": "cp932",
    "x-sjis": "cp932",
    "windows-31j": "cp932",
    "euc_kr": "cp949",
    "ks_c_5601-1987": "cp949",
    "windows-949": "cp949",
    "big5": "big5hkscs",
    "x-x-big5": "big5hkscs",
    "windows-874": "cp874",
    "x-euc-jp": "euc_jp",
    "x-cp1250": "cp1250",
    "x-cp1251": "cp1251",
    "x-cp1252": "cp1252",
    "x-cp1253": "cp1253",
    "x-mac-cyrillic": "mac_cyrillic",
}
# Bytes no text in an ASCII-compatible encoding holds (https://mimesniff.spec.whatwg.org/).
_BINARY_BYTES = bytes([*range(0x00, 0x09), 0x0B, *range(0x0E, 0x1B), *range(0x1C, 0x20)])
# Cloudflare interstitial wording. Trusted only on pages Cloudflare served:
# ordinary maintenance pages also say "just a moment".
_CLOUDFLARE_CHALLENGE_BODY_RE = re.compile(
    r"(?is)\b(checking your browser|just a moment|enable javascript and cookies)\b"
)
# Vendor-neutral bot-mitigation interstitial markers (Akamai, DataDome,
# PerimeterX/HUMAN, Imperva, Amazon, F5, Vercel, Cloudflare block pages).
_BOT_WALL_BODY_RE = re.compile(
    r"(?is)captcha|/cdn-cgi/challenge-platform|automated access|unusual traffic|"
    r"are you a robot|not a robot|verify (?:that )?you are (?:a )?human|"
    r"disable any ad blocker|access denied|access to this page has been denied|"
    r"you have been blocked|incapsula incident|pardon our interruption|"
    r"errors\.edgesuite\.net|the requested url was rejected|security checkpoint"
)
_BOT_WALL_SAMPLE_CHARS = 8192
# A missing page is this URL's problem, not a refusal — even when the site's
# 404 template happens to mention a captcha or "access denied".
_NOT_FOUND_STATUSES = frozenset({404, 410})

# User-facing trace reasons for failures that are the remote site's doing.
_BOT_WALL_REASON = "site doesn't allow automated access"
_STALLED_REASON = "site didn't respond"
_DROPPED_REASON = "site closed the connection"
_INVALID_RESPONSE_REASON = "site sent an invalid response"
_BAD_CERTIFICATE_REASON = "site's certificate couldn't be verified"
_TLS_FAILED_REASON = "secure connection to the site failed"
SITE_UNREACHED_REASON = "site couldn't be reached"

# The server answered and refused this client: its policy, not a fetch failure.
# Status -> (model-facing clause, user-facing trace reason).
_REFUSAL_STATUSES: dict[int, tuple[str, str]] = {
    401: ("remote site requires sign-in", "site requires sign-in"),
    403: ("remote site declined automated access", _BOT_WALL_REASON),
    429: ("remote site is rate-limiting requests", "site is rate-limiting requests"),
    451: (
        "remote site is unavailable for legal reasons",
        "site is unavailable for legal reasons",
    ),
    # LinkedIn's non-standard "request denied" status.
    999: ("remote site declined automated access", _BOT_WALL_REASON),
}

# getaddrinfo codes for a host that does not exist (NXDOMAIN / no address
# record), as opposed to a resolver that could not be reached (EAI_AGAIN).
_NONEXISTENT_HOST_ERRNOS = frozenset(
    code
    for code in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None))
    if code is not None
)


ResolverFn = Callable[[str, int], list[str]]


def _normalize_whitespace(text: str) -> str:
    return " ".join(str(text).split())


def _normalize_content_type(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return text.split(";", 1)[0].strip().lower()


def _extract_charset(raw_content_type: str) -> str | None:
    match = _CHARSET_RE.search(str(raw_content_type or ""))
    return match.group(1) if match is not None else None


def _declared_charset(data: bytes) -> str | None:
    """The encoding an HTML or XML document says it is written in."""
    head = data[:_DECLARATION_BYTES]
    match = _XML_ENCODING_RE.search(head) or _META_CHARSET_RE.search(
        _HTML_COMMENT_BYTES_RE.sub(b" ", head)
    )
    if match is None:
        return None
    label = match.group(1).decode("ascii", errors="ignore")
    # The declaration was readable as ASCII, so the document can't be in UTF-16.
    return "utf-8" if label.lower().startswith("utf-16") else label


def _web_encoding(label: str) -> str:
    """The Python codec for a web encoding label; UTF-8 for one nobody knows."""
    label = label.strip().lower()
    try:
        label = codecs.lookup(label).name
    except LookupError:
        pass
    label = _WEB_ENCODINGS.get(label, label)
    try:
        # codecs also has transforms that decode no text, such as "base64".
        "".encode(label)
    except (LookupError, UnicodeError):
        return "utf-8"
    return label


def _decode_bytes(data: bytes, *, raw_content_type: str) -> str:
    """Decode a response as a browser does: a byte order mark, else what the server says, else
    what the document says about itself, else UTF-8."""
    for mark, encoding in _BYTE_ORDER_MARKS:
        if data.startswith(mark):
            return data[len(mark) :].decode(encoding, errors="replace")
    label = _extract_charset(raw_content_type)
    if label is None:
        content_type = _normalize_content_type(raw_content_type)
        if (
            not content_type
            or content_type in _HTML_CONTENT_TYPES
            or _is_xml_content_type(content_type)
        ):
            label = _declared_charset(data)
    try:
        return data.decode(_web_encoding(label or "utf-8"), errors="replace")
    except UnicodeError:  # a codec for names or numbers rather than text, such as "idna"
        return data.decode("utf-8", errors="replace")


def _looks_binary(data: bytes) -> bool:
    if any(data.startswith(mark) for mark, _encoding in _BYTE_ORDER_MARKS):
        return False
    sample = data[:2048]
    return len(sample.translate(None, _BINARY_BYTES)) != len(sample)


def _is_garbled(text: str) -> bool:
    """Whether text is mostly what no decoding could read: a file sent under a text type, a
    compression this client doesn't know, or an old encoding that nothing names."""
    sample = "".join(text[:20_000].split())
    unread = sum(1 for char in sample if char == "\ufffd" or not (char >= " " and char != "\x7f"))
    return unread * 10 > len(sample) * 3


def _looks_like_html(text: str) -> bool:
    return _HTML_HINT_RE.search(text) is not None


# One piece of a page, in order: a start tag, an end tag or text.
_PagePart = tuple[str, str, list[tuple[str, str | None]]]
_START, _END, _TEXT = "start", "end", "text"


class _PageReader(HTMLParser):
    """Split a page into its title and the tags and text of its body.

    A tokenizer rather than patterns over the source: comments, quoted attribute values, a
    bare ``<`` in a sentence and a script cut off by the reading limit all look like tags or
    text to a pattern, which then drops real sentences or shows markup and code as text.
    """

    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self.parts: list[_PagePart] = []
        self._title_parts: list[str] | None = None
        self._in_head = False
        self._unread: list[str] = []
        self._svg_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._unread:
            if tag in _UNREAD_TAGS:
                self._unread.append(tag)
            return
        if tag == "head":
            self._in_head = True
            return
        if tag in _UNREAD_TAGS:
            self._unread.append(tag)
            return
        if tag == "title" and not self._svg_depth:
            self._title_parts = []
            return
        if self._title_parts is not None:
            return
        if self._in_head:
            if tag in _HEAD_TAGS:
                return
            self._in_head = False
        if tag == "svg":
            self._svg_depth += 1
        self.parts.append((_START, tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        # In HTML the closing slash means nothing on an ordinary element; an SVG shape has it.
        if self._svg_depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self._unread:
            if tag in self._unread:
                while self._unread.pop() != tag:
                    pass
                self.parts.append((_TEXT, " ", []))
            return
        if tag == "title" and self._title_parts is not None:
            text = _normalize_whitespace("".join(self._title_parts))
            self._title_parts = None
            self.title = self.title or text
            return
        if self._title_parts is not None:
            return
        if tag == "head":
            self._in_head = False
            return
        if tag == "svg" and self._svg_depth:
            self._svg_depth -= 1
        self.parts.append((_END, tag, []))

    def handle_data(self, data: str) -> None:
        if self._title_parts is not None:
            self._title_parts.append(data)
        elif not self._unread and not self._in_head:
            self.parts.append((_TEXT, data, []))

    def close(self) -> None:
        super().close()
        if self._title_parts is not None:  # never closed: it is page text, not a title
            self.parts.append((_TEXT, "".join(self._title_parts), []))
            self._title_parts = None


def _read_page(document: str) -> tuple[str, list[_PagePart]]:
    reader = _PageReader()
    reader.feed(document)
    reader.close()
    return reader.title, reader.parts


def _parts_text(parts: list[_PagePart]) -> str:
    """The readable text of page parts: a line per block, and preformatted text (code, tables
    drawn in text) with its own spacing, which carries meaning there."""
    lines: list[str] = []
    buffer: list[str] = []
    pre_depth = 0
    after_tag = False

    def flush(*, preformatted: bool) -> None:
        text = "".join(buffer)
        buffer.clear()
        if preformatted:
            block = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
            while block and not block[0]:
                block.pop(0)
            while block and not block[-1]:
                block.pop()
            lines.extend(block)
        else:
            lines.extend(
                line for line in (_normalize_whitespace(raw) for raw in text.splitlines()) if line
            )

    for kind, value, _attrs in parts:
        beside_tag, after_tag = after_tag, kind != _TEXT
        if kind == _TEXT:
            buffer.append(value)
        elif value == "pre":
            if kind == _START:
                if not pre_depth:
                    flush(preformatted=False)
                pre_depth += 1
            elif pre_depth:
                pre_depth -= 1
                if not pre_depth:
                    flush(preformatted=True)
        elif value == "br" or (value in _BLOCK_TAGS and (kind == _END or not pre_depth)):
            buffer.append("\n")
        elif not pre_depth and (value not in _WORD_TAGS or (beside_tag and kind == _START)):
            buffer.append(" ")
    flush(preformatted=pre_depth > 0)
    return "\n".join(lines)


def _without_landmarks(parts: list[_PagePart]) -> list[_PagePart]:
    """The parts without the page's furniture. A landmark that never ends is kept: nothing says
    where it stops and the content starts."""
    open_at: dict[str, list[int]] = {}
    ends: dict[int, int] = {}
    for index, (kind, tag, _attrs) in enumerate(parts):
        if tag not in _LANDMARK_TAGS or kind == _TEXT:
            continue
        if kind == _START:
            open_at.setdefault(tag, []).append(index)
        elif open_at.get(tag):
            ends[open_at[tag].pop()] = index
    kept: list[_PagePart] = []
    index = 0
    while index < len(parts):
        if index in ends:
            index = ends[index] + 1
            kept.append((_TEXT, " ", []))
            continue
        kept.append(parts[index])
        index += 1
    return kept


def _main_region(parts: list[_PagePart]) -> list[_PagePart] | None:
    """From the page's first main or article to the last end of one of its kind."""
    start = next(
        (i for i, (kind, tag, _) in enumerate(parts) if kind == _START and tag in _MAIN_TAGS),
        None,
    )
    if start is None:
        return None
    tag = parts[start][1]
    for index in range(len(parts) - 1, start, -1):
        if parts[index][0] == _END and parts[index][1] == tag:
            return parts[start:index]
    return None


def _section_parts(parts: list[_PagePart], fragment: str) -> list[_PagePart] | None:
    """The parts from the section a link names: its exact HTML id, else a named anchor."""
    target = unquote(fragment)
    named: int | None = None
    for index, (kind, tag, attrs) in enumerate(parts):
        if kind != _START:
            continue
        if ("id", target) in attrs:
            return parts[index:]
        if named is None and tag == "a" and ("name", target) in attrs:
            named = index
    return None if named is None else parts[named:]


def _extract_html_title_and_text(html_text: str, *, main_content: bool = False) -> tuple[str, str]:
    title, parts = _read_page(html_text)
    return title, _page_text(parts, main_content=main_content)


def _page_text(parts: list[_PagePart], *, main_content: bool = False) -> str:
    if main_content:
        # The page's own content first: its main/article region when it has a real one,
        # otherwise the whole page without its menus, banners, footers and side panels.
        region = _main_region(parts)
        for candidate in (region, _without_landmarks(parts)):
            text = _parts_text(candidate) if candidate is not None else ""
            if len(text) >= _MAIN_REGION_MIN_CHARS:
                return text
    return _parts_text(parts)


def _extract_links(
    html_text: str, base_url: str, *, limit: int = _MAX_LINKS
) -> list[dict[str, str]]:
    return _page_links(_read_page(html_text)[1], base_url, limit=limit)


def _page_links(
    parts: list[_PagePart], base_url: str, *, limit: int = _MAX_LINKS
) -> list[dict[str, str]]:
    """The page's links as text and absolute http(s) address, first occurrence, in page order.

    A reader without a browser can only follow a link it can see the address of.
    """
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    anchor: dict[str, str | None] | None = None
    inner: list[str] = []
    for kind, value, attrs in parts:
        if kind == _TEXT:
            if anchor is not None:
                inner.append(value)
            continue
        if value != "a":
            inner.append(" ")
            continue
        # A link ends at its end tag, or where the next one starts: links don't nest.
        finished, text = anchor, _normalize_whitespace("".join(inner))
        anchor = None
        inner = []
        if kind == _START:
            anchor = {}
            for name, attribute in attrs:
                anchor.setdefault(name, attribute)
        if finished is None:
            continue
        raw = (finished.get("href") or "").strip()
        if not raw or raw.startswith("#"):
            continue
        try:
            address = urljoin(base_url, raw).split("#", 1)[0]
            scheme = urlsplit(address).scheme.lower()
        except ValueError:
            continue
        if scheme not in ("http", "https") or address in seen:
            continue
        text = text or _normalize_whitespace(
            finished.get("aria-label") or finished.get("title") or ""
        )
        if not text:
            continue
        seen.add(address)
        links.append({"text": text[:120], "url": address})
        if len(links) >= limit:
            break
    return links


_PDF_MAX_PAGES = 60


def _pdf_text(body: bytes, *, truncated: bool, timed_out: bool = False) -> str:
    """The text of a PDF's pages, in order, from its first pages; it says when there are more."""
    if timed_out:
        raise WebFetchError(
            "The site sent this PDF too slowly to finish in time, so its text could not be read.",
            recoverable=True,
        )
    if truncated:
        raise WebFetchError(
            "This PDF is larger than the reading limit, so its text could not be read.",
            recoverable=True,
        )
    try:
        import pypdfium2  # noqa: F401
    except ImportError as e:  # the documents extra is not installed
        raise WebFetchError("Reading PDFs is not available here.", recoverable=True) from e
    from ..documents import PDFIUM_LOCK
    from ..documents.pdf_reading import open_pdf, page_additions, page_text

    with PDFIUM_LOCK:
        try:
            document = open_pdf(body)
        except Exception as e:  # noqa: BLE001 - any parser failure is this file's problem
            raise WebFetchError("This PDF could not be opened.", recoverable=True) from e
        pages: list[str] = []
        try:
            count = len(document)
            for index in range(min(count, _PDF_MAX_PAGES)):
                page = document[index]
                try:
                    pages += [page_text(page), page_additions(document, page)]
                finally:
                    page.close()
        finally:
            document.close()
    text = "\n\n".join(text.strip() for text in pages if text.strip())
    if text and count > _PDF_MAX_PAGES:
        # First, so that a shortened result still says it.
        return f"[Only the first {_PDF_MAX_PAGES} of this PDF's {count} pages are here.]\n\n{text}"
    return text


def _is_json_content_type(content_type: str) -> bool:
    return content_type in _JSON_CONTENT_TYPES or content_type.endswith("+json")


def _is_xml_content_type(content_type: str) -> bool:
    return content_type in _XML_CONTENT_TYPES or content_type.endswith("+xml")


def _is_text_like_content_type(content_type: str) -> bool:
    if not content_type:
        return True
    if content_type.startswith("text/"):
        return True
    if _is_json_content_type(content_type):
        return True
    if _is_xml_content_type(content_type):
        return True
    return content_type in _EXTRA_TEXT_CONTENT_TYPES


def _clip_text(text: str, *, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def _coerce_max_chars(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as e:
        raise WebFetchError(
            f"max_chars must be between 1 and {_MAX_MAX_CHARS}.",
            recoverable=True,
        ) from e
    if value <= 0 or value > _MAX_MAX_CHARS:
        raise WebFetchError(
            f"max_chars must be between 1 and {_MAX_MAX_CHARS}.",
            recoverable=True,
        )
    return value


def _split_url(raw_url: str) -> tuple[str, Any]:
    url = str(raw_url or "").strip()
    if not url:
        raise WebFetchError("url must be a non-empty string.", recoverable=True)
    try:
        split = urlsplit(url)
    except ValueError as exc:
        raise WebFetchError(
            "Use an absolute http:// or https:// URL with a valid host.", recoverable=True
        ) from exc
    if not split.scheme:
        raise WebFetchError(
            "A relative link cannot be read. Use the full http:// or https:// URL from a source.",
            recoverable=True,
        )
    scheme = split.scheme.lower()
    if scheme not in {"http", "https"}:
        raise WebFetchError(
            "Unsupported URL scheme. Use an absolute http:// or https:// URL.",
            recoverable=True,
        )
    if not split.hostname or not valid_web_host(split.hostname):
        raise WebFetchError("URL must include a valid host.", recoverable=True)
    if "\\" in url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise WebFetchError(
            "The URL holds a space, a line break or a backslash. Write a space inside an address "
            "as %20, and put nothing else beside the address.",
            recoverable=True,
        )
    if split.username is not None or split.password is not None:
        raise WebFetchError("Embedded URL credentials are not allowed.", recoverable=True)
    try:
        if split.port == 0 or split.netloc.endswith(":"):
            raise ValueError("Invalid port")
    except ValueError as e:
        raise WebFetchError("URL has an invalid port value.", recoverable=True) from e
    return url, split


def _blocked_ip_reason(ip: ipaddress._BaseAddress) -> str | None:
    # Apply the same restrictions to the destination after translation. Keep
    # the original IPv6 address for DNS pinning and the actual connection.
    ip = reached_address(ip)
    if ip.is_loopback:
        return "loopback"
    if ip.is_private:
        return "private"
    if ip.is_link_local:
        return "link-local"
    if ip.is_multicast:
        return "multicast"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_reserved:
        return "reserved"
    if isinstance(ip, ipaddress.IPv4Address):
        if any(ip in network for network in _BLOCKED_IPV4_NETWORKS):
            return "cloud-metadata-or-special-range"
    return None


def _resolve_host_addresses(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        if isinstance(e, socket.gaierror) and e.errno in _NONEXISTENT_HOST_ERRNOS:
            # The name does not exist: a bad URL, not a DNS outage, so the model
            # can recover with a different source and web tools stay available.
            raise WebFetchError(
                f"Host '{host}' does not exist ({e}). Check the URL or use a different source.",
                recoverable=True,
            ) from e
        raise WebFetchError(f"Failed to resolve host '{host}': {e}") from e

    addresses: list[str] = []
    seen: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        if not sockaddr:
            continue
        ip_text = str(sockaddr[0] or "").strip()
        if not ip_text:
            continue
        if ip_text not in seen:
            seen.add(ip_text)
            addresses.append(ip_text)
    if not addresses:
        raise WebFetchError(f"Host '{host}' did not resolve to any IP address.")
    return addresses


def _blocked_host_error(host: str, reason: str) -> WebFetchError:
    # Refusing this address says nothing about the web: public pages stay readable, as after a
    # redirect to such an address.
    return WebFetchError(
        f"Blocked URL host '{host}': {reason} web_fetch reads public web pages only.",
        recoverable=True,
    )


def _validate_fetch_target(
    url: str, *, resolver: ResolverFn, proxy_may_resolve: bool = False
) -> None:
    """``proxy_may_resolve``: the request goes out by the environment's own route, so a declared
    address-checking proxy (``address_checking_proxy``) resolves and checks the name instead."""
    _url, split = _split_url(url)
    host = str(split.hostname or "")
    host_normalized = host.rstrip(".").casefold()
    if host_normalized == "localhost" or host_normalized.endswith(".localhost"):
        raise _blocked_host_error(host, "localhost is not allowed.")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        reason = _blocked_ip_reason(literal_ip)
        if reason is not None:
            raise _blocked_host_error(host, f"{reason} address is not allowed.")
        return

    if proxy_may_resolve and address_checking_proxy(_url) is not None:
        return

    port = split.port
    if port is None:
        port = 443 if split.scheme.lower() == "https" else 80

    resolved_ips = resolver(host, port)
    blocked_entries: list[str] = []
    for ip_text in resolved_ips:
        try:
            parsed = ipaddress.ip_address(ip_text)
        except ValueError as e:
            raise WebFetchError(
                f"Resolver returned a non-IP address for host '{host}': {ip_text!r}"
            ) from e
        reason = _blocked_ip_reason(parsed)
        if reason is not None:
            blocked_entries.append(f"{parsed.compressed} ({reason})")

    if blocked_entries:
        details = ", ".join(blocked_entries)
        raise _blocked_host_error(host, f"resolved to blocked/local address(es): {details}.")


_REMOTE_BLOCK_GUIDANCE = (
    " The block is the site's own policy, not a fetch failure; do not retry "
    "this host — use a different source."
)
_REMOTE_FAILURE_GUIDANCE = (
    " The failure is specific to this site, not a web outage; do not retry "
    "this host — use a different source."
)
SITE_UNREACHED_GUIDANCE = (
    " This may be that site alone, so other pages may still be readable; do not retry this host "
    "— use a different source."
)


def _looks_like_bot_wall(response_headers: dict[str, str], body_sample: str) -> bool:
    if str(response_headers.get("cf-mitigated") or "").strip().casefold() == "challenge":
        return True
    # AWS WAF sets this only when it served a CAPTCHA/challenge instead of the page.
    if str(response_headers.get("x-amzn-waf-action") or "").strip():
        return True
    server = str(response_headers.get("server") or "").strip().casefold()
    if "cloudflare" in server and _CLOUDFLARE_CHALLENGE_BODY_RE.search(body_sample):
        return True
    return _BOT_WALL_BODY_RE.search(body_sample) is not None


def _classify_http_status_error(
    *,
    status_code: int,
    final_url: str,
    response_headers: dict[str, str],
    decoded_body: str,
) -> tuple[str, bool, str]:
    """Return (error message, blocked_by_remote_site, remote_site_reason)."""
    prefix = f"HTTP error {status_code} while fetching '{final_url}'"
    # Bot walls also arrive as 401 (DataDome), 405 (AWS WAF), or 503 (Amazon),
    # so the interstitial is recognized by its markers, not only by 403.
    if status_code not in _NOT_FOUND_STATUSES and _looks_like_bot_wall(
        response_headers, decoded_body[:_BOT_WALL_SAMPLE_CHARS]
    ):
        return (
            f"{prefix}: remote site blocked automated retrieval with anti-bot/challenge "
            "protection." + _REMOTE_BLOCK_GUIDANCE,
            True,
            _BOT_WALL_REASON,
        )
    refusal = _REFUSAL_STATUSES.get(status_code)
    if refusal is not None:
        clause, reason = refusal
        return f"{prefix}: {clause}." + _REMOTE_BLOCK_GUIDANCE, True, reason
    return f"{prefix}.", False, ""


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _remote_transport_failure_reason(error: httpx.HTTPError) -> str:
    """Trace reason when a transport failure is specific to the remote host, else "".

    Qualifies only once the host was reached: a TLS handshake the server
    completed badly (untrusted certificate, protocol failure) or a connection
    the server dropped. Connect-phase failures (refused, unreachable, proxy)
    stay environment-level, since a network outage looks the same.
    """
    chain = list(_exception_chain(error))
    if "CERTIFICATE_VERIFY_FAILED" in str(error) or any(
        isinstance(exc, ssl.SSLCertVerificationError) for exc in chain
    ):
        return _BAD_CERTIFICATE_REASON
    if any(isinstance(exc, ssl.SSLError) for exc in chain):
        return _TLS_FAILED_REASON
    if isinstance(error, httpx.ReadError | httpx.WriteError):
        return _DROPPED_REASON
    if isinstance(error, httpx.RemoteProtocolError):
        detail = str(error).casefold()
        if "disconnect" in detail or "closed" in detail:
            return _DROPPED_REASON
        return _INVALID_RESPONSE_REASON
    return ""


def _with_guidance(message: str, guidance: str) -> str:
    return message.rstrip().rstrip(".") + "." + guidance


_EMPTY_PAGE_NOTE = "The page showed no readable text without its scripts; try another source."


def web_fetch(
    *,
    url: str,
    max_chars: int = _DEFAULT_MAX_CHARS,
    transport: httpx.BaseTransport | None = None,
    main_content: bool = False,
    include_links: bool = False,
    max_bytes: int | None = None,
    read_pdf: bool = False,
) -> dict[str, Any]:
    """A page longer than the byte limit is read up to that limit and marked truncated: a
    long article's opening is still worth reading, where refusing the page gives nothing."""
    # Defense-in-depth runtime guard: even if a web_fetch call reaches this layer
    # through a path that bypassed tool registration (resume/replay, patched tool
    # tables), the master web-tools switch still hard-blocks execution.
    # Lazy import to avoid a module-level import cycle with config.
    from ..config import resolve_web_tools_enabled

    if not resolve_web_tools_enabled(None):
        raise WebFetchError(
            "web_fetch is disabled by the web-tools policy "
            "(ALYSIS_WEB_TOOLS=off / web_tools_enabled=false). "
            "No network fetch was performed.",
            recoverable=False,
        )
    raw_input_url = str(url or "").strip()
    requested_url, _split = _split_url(
        normalize_web_url(raw_input_url)
        or canonicalize_web_url_input(raw_input_url)
        or raw_input_url
    )
    clipped_max_chars = _coerce_max_chars(max_chars)

    resolver: ResolverFn = _resolve_host_addresses
    timeout_budget = build_http_timeout_budget(_DEFAULT_TIMEOUT_SECONDS, profile="fetch")

    current_url = requested_url
    final_url = requested_url
    status_code = 0
    raw_content_type = ""
    body = b""
    body_truncated = False
    response_headers: dict[str, str] = {}

    _validate_fetch_target(current_url, resolver=resolver, proxy_may_resolve=transport is None)
    try:
        response = asyncio.run(
            safe_http_request(
                "GET",
                current_url,
                timeout=_DEFAULT_TIMEOUT_SECONDS,
                max_bytes=max_bytes or _MAX_RESPONSE_BYTES,
                allow_redirects=True,
                max_redirects=_MAX_REDIRECTS,
                headers=_TEXT_HEADERS,
                _transport=transport,  # type: ignore[arg-type]
                _resolver=resolver,
                truncate=True,
                total_timeout=_TOTAL_TIMEOUT_SECONDS,
                blocked_reason=_blocked_ip_reason,
            )
        )
    except (httpx.InvalidURL, ValueError) as e:
        raise WebFetchError(
            "Invalid page or redirect address. Try a different full URL.", recoverable=True
        ) from e
    except SafeHttpError as e:
        # safe_http classifies URL-/host-specific failures (oversized body,
        # redirect problems, blocked or invalid hosts) as recoverable; propagate
        # that so one bad target does not disable web tools for the whole turn.
        raise WebFetchError(str(e), recoverable=getattr(e, "recoverable", False)) from e
    except httpx.TimeoutException as e:
        timeout_message = format_http_timeout_error(
            operation=f"web_fetch request to '{current_url}'",
            budget=timeout_budget,
            error=e,
        )
        if isinstance(e, httpx.ReadTimeout | httpx.WriteTimeout):
            # The connection was already up (a stalled connect raises
            # ConnectTimeout), so the network works: this host is slow or
            # deliberately stalls automated clients.
            raise WebFetchError(
                _with_guidance(timeout_message, _REMOTE_FAILURE_GUIDANCE),
                recoverable=True,
                remote_site_reason=_STALLED_REASON,
            ) from e
        raise WebFetchError(
            timeout_message,
            site_unreached=isinstance(e, httpx.ConnectTimeout),
            host=str(_split.hostname),
        ) from e
    except httpx.HTTPError as e:
        failure_message = f"HTTP request failed for '{current_url}': {e}"
        transport_reason = _remote_transport_failure_reason(e)
        if transport_reason:
            raise WebFetchError(
                _with_guidance(failure_message, _REMOTE_FAILURE_GUIDANCE),
                recoverable=True,
                remote_site_reason=transport_reason,
            ) from e
        # A proxy that can't reach the site says so itself (a 502 or 504 to CONNECT).
        raise WebFetchError(
            failure_message,
            site_unreached=isinstance(e, httpx.ConnectError | httpx.ProxyError),
            host=str(_split.hostname),
        ) from e

    status_code = int(response.status_code)
    final_url = str(response.url)
    raw_content_type = str(response.headers.get("content-type") or "")
    response_headers = {str(key).lower(): str(value) for key, value in response.headers.items()}
    body = response.content
    body_truncated = bool(response.extensions.get("alysis_truncated"))

    content_type = _normalize_content_type(raw_content_type)
    decoded = _decode_bytes(body, raw_content_type=raw_content_type)
    # The site responded, so the web itself is reachable: an HTTP error status or
    # unusable payload is specific to this URL and the model can recover by
    # choosing a different source. Only genuine connectivity signals (DNS
    # resolution outage, connect failures and connect timeouts) remain
    # unrecoverable.
    if status_code >= 400:
        status_message, blocked_by_remote_site, remote_site_reason = _classify_http_status_error(
            status_code=status_code,
            final_url=final_url,
            response_headers=response_headers,
            decoded_body=decoded,
        )
        raise WebFetchError(
            status_message,
            recoverable=True,
            blocked_by_remote_site=blocked_by_remote_site,
            remote_site_reason=remote_site_reason,
            site_answered=True,
        )

    is_pdf = content_type == "application/pdf" or body[:5] == b"%PDF-"
    if is_pdf:
        content_type = "application/pdf"
    if not (read_pdf and is_pdf) and content_type and not _is_text_like_content_type(content_type):
        raise WebFetchError(
            f"Unsupported content type for web_fetch: '{content_type}'. Only text-like responses "
            "are supported.",
            recoverable=True,
            site_answered=True,
        )
    if not content_type and _looks_binary(body):
        raise WebFetchError(
            "Unsupported binary response without a text-like content type.",
            recoverable=True,
            site_answered=True,
        )

    title = ""
    links: list[dict[str, str]] = []
    fragment_found = None
    section_clipped = False
    if read_pdf and is_pdf:
        readable_content = _pdf_text(
            body,
            truncated=body_truncated,
            timed_out=bool(response.extensions.get("alysis_timed_out")),
        )
        body_truncated = False  # the text is whole; clipping below marks a long one
    elif content_type in _HTML_CONTENT_TYPES or (not content_type and _looks_like_html(decoded)):
        if not content_type:
            content_type = "text/html"
        title, page_parts = _read_page(decoded)
        extracted = _page_text(page_parts, main_content=main_content)
        readable_content = extracted
        # Fragments stay local: the HTTP request and all address checks use the
        # document URL. Apply the character budget at the linked section.
        fragment = raw_input_url.partition("#")[2]
        if fragment:
            section = _section_parts(page_parts, fragment)
            fragment_found = section is not None
            if section is not None:
                readable_content = _page_text(section)
                section_clipped = readable_content != extracted
        if include_links:
            links = _page_links(page_parts, final_url or requested_url)
    elif _is_json_content_type(content_type):
        try:
            parsed_json = json.loads(decoded)
        except json.JSONDecodeError:
            readable_content = decoded
        else:
            readable_content = json.dumps(parsed_json, ensure_ascii=False, indent=2)
    else:
        if not content_type:
            content_type = "text/plain"
        readable_content = decoded

    if _is_garbled(readable_content):
        raise WebFetchError(
            "The site sent something that is not readable text, or text in an encoding it does not "
            "name. Use a different source.",
            recoverable=True,
            site_answered=True,
        )
    readable_content = readable_content.replace("\r\n", "\n").replace("\r", "\n")
    clipped_content, clipped = _clip_text(readable_content, max_chars=clipped_max_chars)
    truncated = bool(body_truncated or clipped or section_clipped)

    return {
        "url": requested_url,
        "final_url": final_url,
        "status_code": status_code,
        "content_type": content_type,
        "title": title,
        "content": clipped_content,
        "truncated": truncated,
        **({"fragment_found": fragment_found} if fragment_found is not None else {}),
        **({"links": links} if include_links else {}),
        **({} if readable_content.strip() else {"note": _EMPTY_PAGE_NOTE}),
        "backend": "httpx",
        **(
            {"raw_input_url": raw_input_url}
            if raw_input_url and raw_input_url != requested_url
            else {}
        ),
    }
