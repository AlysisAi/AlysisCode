"""Screen assistant prose before it enters the Owls display or archive."""

from __future__ import annotations

import json
import re
from itertools import pairwise
from string import Formatter
from urllib.parse import urlsplit

import regex

from ..bots.owl_language import normalized
from ..bots.owl_rules import IDENTITY, SECTIONS
from ..bots.owl_system import ROUTINE_QUIET, section_header
from ..bots.reply_style import owl_reply_body
from ..ide.protocol import redact_secrets
from ..owls_failures import diagnostic_record, says_more
from ..private_text import holds_private_text, without_private_text

# Reserved channel delimiters, including unclosed reasoning on Stop. A tool
# name, field name, Markdown heading or data format has no such meaning.
_CONTROL_FRAME = re.compile(
    r"(?im)</?(?:think|follow_ups)>|<SYSTEM_(?:MESSAGE|NOTIFICATION)\b|"
    r"^[ \t]*```owl-source(?:[ \t]|$)"
)


def _decoded(text: str) -> str:
    """The text with its quoted assignments and escaped values as they read."""
    if '"' not in text or ("\\" not in text and "{" not in text):
        return ""
    decoded: list[str] = []
    decoder = json.JSONDecoder()
    copied = pos = 0
    while (start := text.find('"', pos)) != -1:
        try:
            value, pos = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        decoded.extend((text[copied:start], value))
        copied = pos
    return "".join(decoded) + text[copied:]


def _inspection_text(text: str) -> str:
    """Expose quoted assignments and escaped values to the same privacy checks as prose."""
    decoded = _decoded(text)
    return f"{text}\n{decoded}" if decoded else text


def _nothing_but_records(text: str) -> bool:
    return any(diagnostic_record(view, authored=True) for view in (text, _decoded(text)) if view)


def fetch_host(data: dict) -> str | None:
    """Only a bounded public host can appear in fetch activity, never URL or query data."""
    try:
        raw = data.get("host") or urlsplit(str(data.get("url", ""))).hostname
        if not isinstance(raw, str) or not raw or len(raw) > 253:
            return None
        host = raw.encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return None
    labels = host.split(".")
    if (
        len(host) <= 253
        and len(labels) > 1
        and not labels[-1].isdigit()
        and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        and redact_secrets(host) == host
        and not diagnostic_record(host)
    ):
        return host
    return None


def memory_summary(value: str) -> str:
    """Legacy store display only. Never copy a preference into an Owl turn receipt."""
    detail = screened_prose(" ".join(value.split()), private_values=set(), questions=[])
    if not detail:
        return "Saved a preference."
    return "Saved: " + (detail if len(detail) <= 150 else detail[:149].rstrip() + "…")


def _has_reference(plain: str, value: str) -> bool:
    reference = normalized(value)
    if not reference or reference not in plain:
        return False
    # Identifiers can touch words in scripts written without spaces. Keep
    # punctuation delimiters even where Unicode treats them as word-internal.
    pattern = r"(?:(?<!\w)|\b)" + regex.escape(reference) + r"(?:(?!\w)|\b)"
    return bool(regex.search(pattern, plain, regex.WORD))


_SECTION_RULES = {section_header(label): rules for label, rules in SECTIONS}


def _contains_prompt_section(text: str, *, owl_name: str = "") -> bool:
    """A section needs its own header line and the corresponding private payload."""
    if "[" not in text:
        return False
    for header, body in pairwise(text.splitlines()):
        rules = _SECTION_RULES.get(header.strip())
        if not rules:
            continue
        # A partial identity can expose the configured name in any language.
        if rules == IDENTITY and owl_name and _has_reference(normalized(body), owl_name):
            return True
        # Require all the template's literal content, excluding profile substitutions.
        if all(literal in body for literal, *_ in Formatter().parse(rules)):
            return True
    return False


def _held_back(text: str, private_values: set[str], *, owl_name: str = "") -> str | None:
    """What keeps ``text`` from the person, said to the owl that wrote it, or None."""
    inspected = _inspection_text(text)
    plain = normalized(inspected)
    # A report can quote the marker. Only a standalone value belongs to the protocol.
    if plain.strip() == ROUTINE_QUIET.casefold():
        return "only an internal marker"
    if holds_private_text(inspected):
        return "a password, a key or another secret"
    if _nothing_but_records(text):
        return "nothing but lines of an error report or a log"
    if frame := _CONTROL_FRAME.search(inspected):
        return f"the internal marker {frame[0].strip()}"
    if _contains_prompt_section(inspected, owl_name=owl_name):
        return "your own instructions"
    for value in sorted(private_values):
        if _has_reference(plain, value):
            return f"the internal name {value}"
    return None


def screened_body(text: str, private_values: set[str], *, owl_name: str = "") -> str:
    """Keep authored formatting, including paragraph breaks between streamed chunks."""
    text = owl_reply_body(text)
    return "" if _held_back(text, private_values, owl_name=owl_name) is not None else text


def held_back(text: str, private_values: set[str], *, chat: bool) -> str | None:
    """What keeps this whole answer from the person, or None. Empty: it says nothing but a value."""
    # A secret is hidden in place, so it doesn't keep the rest from the person.
    if not (text := without_private_text(owl_reply_body(text)).strip()):
        return None
    if chat and not chat_answer(text):
        return ""
    return _held_back(text, private_values)


_CHAT_RECORD = re.compile(
    r'(?i)"(?:toolCallId|tool_calls?|rawInput|sessionId|turnId|stepId|call_id)"\s*:'
)
_CHAT_INTERNAL = regex.compile(
    r"(?i)\b(?:mcp__[\w-]+|(?:tool_)?call_[\w-]+|(?:tool|call|session|turn|step|run)[_-](?:\d+|[a-f\d]{8,})"
    r"|send_owl_message|web_search|web_fetch|fs_(?:read|write)|read_file|write_file)\b|"
    r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|"
    r"(?:^|\n)\s*(?:\[\d{4}-\d\d-\d\d[T ]|(?:DEBUG|TRACE|INFO|ERROR)\s*[:\[])[^\n]*"
)
_WORDS = regex.compile(r"[\p{L}\p{N}]")
# From the first bracket of a JSON value to the last, also of one that was cut short.
_JSON_VALUES = re.compile(r"(?s)\{.*\}|\{.*")


def chat_answer(text: str) -> str:
    """Check a complete message, including escaped and split control values. One that is nothing but
    such values isn't an answer; one that only mentions them, or a place, is the owl's own words."""
    # Bare records belong to the transport. Fenced examples and tables are authored text.
    if text.lstrip().startswith(("{", "[")):
        try:
            if isinstance(json.loads(text), (dict, list)):
                return ""
        except (ValueError, RecursionError):
            pass
    inspected = _inspection_text(text)
    for view in (inspected, normalized(inspected)):
        if _CHAT_RECORD.search(view) and not says_more(_JSON_VALUES.sub(" ", text)):
            return ""
        if _CHAT_INTERNAL.search(view) and not _WORDS.search(_CHAT_INTERNAL.sub(" ", view)):
            return ""
    return text


_NOTE_CONTROL = regex.compile(
    r"(?i)[{}\[\]<>`\\\r\n]|(?:^|[\s(\"'])(?:[a-z]:|~|\.\.?)?/|"
    r"\b(?:[\w.-]+__[\w.-]+|[\w]+_[\w]+|(?:call|turn|tool|step|session)[-:]\S+)\b|"
    r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|"
    r"\p{Sentence_Terminal}+(?:\s+|\b)(?=\S)"
)


def chat_note(text: str) -> str:
    """A public note is one plain sentence. Never forward a structured preview."""
    if (
        len(text) > 180
        or not chat_answer(text)
        or _CHAT_INTERNAL.search(_inspection_text(text))
        or _CHAT_INTERNAL.search(normalized(text))
        or _NOTE_CONTROL.search(normalized(text))
        or _NOTE_CONTROL.search(text)
    ):
        return ""
    return " ".join(text.split())


def review_draft(draft: str, *, owl_name: str = "") -> str:
    """Share only the visible reply with a reviewer, or the exact quiet-run receipt."""
    if draft.strip() == ROUTINE_QUIET:
        return ROUTINE_QUIET
    return screened_body(draft, set(), owl_name=owl_name).strip()


def screened_prose(
    text: str,
    *,
    private_values: set[str],
    questions: list[str],
) -> str:
    """Protect private data and protocol boundaries. Task outcomes belong to the turn."""
    text = screened_body(text, private_values).strip()
    # Remove only a verbatim leading echo of a published decision. Dropping
    # punctuation and combining marks can turn different answers into matches.
    for question in sorted(questions, key=len, reverse=True):
        if not (label := question.strip()):
            continue
        echo = regex.match(regex.escape(label), text, regex.FULLCASE | regex.IGNORECASE)
        if echo:
            rest = text[echo.end() :]
            if (
                not rest
                or rest.startswith(("\n", "\r"))
                or regex.search(r"\p{Sentence_Terminal}$", label)
                or (rest[0].isspace() and regex.search(r"\p{P}$", label))
            ):
                return rest.lstrip()
    return text
