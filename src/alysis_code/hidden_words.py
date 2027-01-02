"""Words a person wrote that their owl hid for good: the Owls host's ``hide_secret`` step.

The host masks a password, code, key or card number in its own copies of the conversation. The
engine keeps its own copies too, and the same words leave them:

- the session log and its in-memory records, at once, and every record written afterwards;
- the files the session keeps beside its log (long tool results, summaries), at once;
- the conversation the model is sent, once the turn ends, with what a shortening of it saved
  beside the log in that turn. During a turn, provider state attached to its messages
  (reasoning, signatures) must reach the provider exactly as it was made, or the next request
  of that turn fails; after the turn every provider accepts a message without it, so a message
  whose provider state holds the words loses that state;
- every other copy the session's host keeps (``hidden_word_keepers``: the prompts its protocol
  bridge queued, the logs of conversations it resumed into this one, the sessions of helpers the
  chat told them), at once.

A copy that could not be cleared, because its file or database was in use, is tried again when the
turn ends, before the next one begins and when the session closes.

Only the words themselves are masked; nothing records what they were. A value shorter than
``CHANCE_LENGTH`` turns up by chance inside dates, numbers, ids and longer words, so outside the
person's own words it is masked only where it stands apart. In their own words the exact text goes
wherever it is, glued to other letters or not, unless they also wrote it on its own somewhere: then
that is where it goes, and their phone numbers, dates and words that hold it by chance stay whole. Nothing is masked in the fields that name, place or time a record (its id, type,
role, name, paths and times), nor in encoded bytes such as a picture: the engine reads its records
back by them, and no one writes their words there. A call's arguments and a tool's result are words,
whatever their fields are called, and a number in them that is the value is masked as well. Text
that is JSON stays JSON: there the mask of a number is a string.
"""

from __future__ import annotations

import html
import json
import os
import re
import stat
import threading
from collections.abc import Callable, Iterable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from .atomic_io import replace_file
from .llm.metadata import (
    DEEPSEEK_REASONING_CONTENT_KEY,
    OPENROUTER_REASONING_DETAILS_KEY,
    OPENROUTER_REASONING_KEY,
    PROVIDER_METADATA_KEY,
)

# The host's own mask, so a person sees the same dots in every copy.
MASK = "\u2022" * 6
MIN_CHARS = 4
MAX_CHARS = 2048
# A value shorter than this can turn up by chance; the host uses the same length.
CHANCE_LENGTH = 8
# A file beside the log larger than this is no summary or tool result the session wrote.
_LARGEST_SIDE_FILE = 64 * 1024 * 1024
_PROVIDER_STATE_KEYS = frozenset(
    {
        PROVIDER_METADATA_KEY,
        DEEPSEEK_REASONING_CONTENT_KEY,
        OPENROUTER_REASONING_KEY,
        OPENROUTER_REASONING_DETAILS_KEY,
    }
)
# The last word of a field's name (``tool_call_id``, ``createdAt``, ``mimeType``, ``repo_root``)
# when the field names, places or times its record.
_NAMING_WORDS = frozenset(
    {
        "id",
        "ids",
        "type",
        "types",
        "kind",
        "role",
        "name",
        "names",
        "object",
        "status",
        "model",
        "provider",
        "owner",
        "path",
        "paths",
        "relpath",
        "dir",
        "workdir",
        "root",
        "cwd",
        "mime",
        "format",
        "encoding",
        "ts",
        "at",
        "time",
        "timestamp",
        "date",
    }
)
# A call's parameters and its result are words the owl, the person or a tool wrote, whatever
# their fields are called.
_WORDS_FIELDS = frozenset(
    {"arguments", "args", "input", "result", "output", "structuredContent", "structured_content"}
)
# The fields beside ``data`` that say it holds encoded bytes.
_MEDIA_TYPE_FIELDS = frozenset({"media_type", "mediaType", "mime_type", "mimeType", "mime"})
_FIELD_WORDS = re.compile(r"[_\-\s]+|(?<=[a-z0-9])(?=[A-Z])")
# A digit joined to a digit through one of these is part of one number (dates, times, amounts).
_NUMBER_JOINS = frozenset("-:./,")
# An escape just before a value parts it from a letter: ``\n2026``, ``%201234``.
_ESCAPE_END = re.compile(r"(?:\\[nrtbf]|\\u[0-9A-Fa-f]{4}|%[0-9A-Fa-f]{2})$")


class _ChanceForm(str):
    """A spelling of a value shorter than ``CHANCE_LENGTH``: masked only where it stands apart,
    but for the person's own words, where it goes wherever it is."""

    __slots__ = ()


class _ApartForm(_ChanceForm):
    """A short value the person also wrote on its own: masked only where it stands apart, in their
    own words too."""

    __slots__ = ()


def _strictness(form: str) -> int:
    if isinstance(form, _ApartForm):
        return 0
    return 1 if isinstance(form, _ChanceForm) else 2


def forms_of(value: str) -> tuple[str, ...]:
    """Every spelling of ``value`` a record, a log line or a file can hold, longest first: as
    written, as an owl's reference material and a web page spell it, and each of these JSON-escaped
    with and without ASCII escapes, and escaped twice (JSON inside JSON). The spellings of a value
    shorter than ``CHANCE_LENGTH`` are masked only where they stand apart."""
    # The session store loads this module, and quick commands load it without the agent.
    from .agent.owl_source_content import inside_fence

    spellings = {value, inside_fence(value), html.escape(value, quote=False), html.escape(value)}
    for written in tuple(spellings):
        for ascii_only in (True, False):
            once = json.dumps(written, ensure_ascii=ascii_only)[1:-1]
            spellings.add(once)
            spellings.add(json.dumps(once, ensure_ascii=ascii_only)[1:-1])
    kind = _ChanceForm if len(value) < CHANCE_LENGTH else str
    return merged_forms(kind(form) for form in spellings if len(form) >= MIN_CHARS)


def merged_forms(*groups: Iterable[str]) -> tuple[str, ...]:
    """The forms of every group once, longest first. Where values share a spelling, the stricter
    rule wins: a long value's (masked wherever it is) over a short one's."""
    chosen: dict[str, str] = {}
    for group in groups:
        for form in group:
            if not isinstance(form, str) or not form:
                continue
            held = chosen.get(form)
            if held is None or _strictness(form) > _strictness(held):
                chosen[form] = form
    return tuple(sorted(chosen.values(), key=lambda form: (-len(form), form)))


def spoken_forms(value: Any) -> tuple[str, ...]:
    """The forms of a value the host was asked to hide, or none when it is no such value. A
    model may add spaces around it; the host hides it as the person wrote it, so both count."""
    if not isinstance(value, str):
        return ()
    found: list[str] = []
    for candidate in dict.fromkeys((value, value.strip())):
        if MIN_CHARS <= len(candidate) <= MAX_CHARS:
            found.extend(forms_of(candidate))
    return merged_forms(found)


def holds(value: Any, forms: Sequence[str]) -> bool:
    """Whether masking would change ``value``: the words are in it where someone wrote them."""
    return bool(forms) and masked(value, forms) is not value


def _word_char(char: str) -> bool:
    """What ids, hashes and other machine words are made of: Latin letters, digits and "_"
    (``call_1234``). A letter of another script glued to a code is someone writing it
    (``验证码482193``), never part of an id."""
    return char == "_" or char.isdecimal() or ("a" <= char.lower() <= "z" and char.isascii())


def _apart_before(text: str, at: int) -> bool:
    first = text[at]
    if at == 0 or not _word_char(first):
        return True
    before = text[at - 1]
    if _word_char(before):
        return _ESCAPE_END.search(text[max(0, at - 6) : at]) is not None
    return not (
        first.isdecimal() and before in _NUMBER_JOINS and at >= 2 and text[at - 2].isdecimal()
    )


def _apart_after(text: str, end: int) -> bool:
    last = text[end - 1]
    if end >= len(text) or not _word_char(last):
        return True
    after = text[end]
    if _word_char(after):
        return False
    return not (
        last.isdecimal()
        and after in _NUMBER_JOINS
        and end + 1 < len(text)
        and text[end + 1].isdecimal()
    )


def _mask_apart(text: str, form: str, mask: str) -> str:
    parts: list[str] = []
    start = 0
    at = text.find(form)
    while at != -1:
        end = at + len(form)
        if _apart_before(text, at) and _apart_after(text, end):
            parts.append(text[start:at])
            parts.append(mask)
            start = end
            at = text.find(form, end)
        else:
            at = text.find(form, at + 1)
    if not parts:
        return text
    parts.append(text[start:])
    return "".join(parts)


def mask_text(text: str, forms: Sequence[str], mask: str = MASK, *, exact: bool = False) -> str:
    """``text`` with the words masked; ``exact`` masks a short value wherever it is too, as in
    the words the person wrote it in."""
    for form in forms:
        if form in text:
            if isinstance(form, _ChanceForm) and (not exact or isinstance(form, _ApartForm)):
                text = _mask_apart(text, form, mask)
            else:
                text = text.replace(form, mask)
    return text


# The strings and the numbers of a JSON text.
_JSON_WORDS = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?', re.DOTALL)


def _is_json(text: str) -> bool:
    if not text.lstrip().startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _json_text(value: Any, **options: Any) -> str:
    """``value`` as JSON in its own script, or in escapes where that can't be stored as text."""
    text = json.dumps(value, ensure_ascii=False, **options)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, **options)
    return text


def _mask_words(text: str, forms: Sequence[str], *, exact: bool = False) -> str:
    """``mask_text``, but JSON text (a call's arguments, a tool's result) stays JSON text: the
    words are masked inside its strings, and a number that holds them becomes the masked string."""
    out = mask_text(text, forms, exact=exact)
    if out == text or not _is_json(text):
        return out

    def mask_part(match: re.Match[str]) -> str:
        part = match.group()
        if not part.startswith('"'):
            return part if mask_text(part, forms, exact=exact) == part else _json_text(MASK)
        if not any(form in part for form in forms):
            return part
        value = json.loads(part)
        words = _mask_words(value, forms, exact=exact)
        return part if words == value else _json_text(words)

    return _JSON_WORDS.sub(mask_part, text)


def _names_record(key: Any) -> bool:
    if not isinstance(key, str) or not key:
        return False
    words = [word for word in _FIELD_WORDS.split(key) if word]
    return bool(words) and words[-1].lower() in _NAMING_WORDS


def _encoded_bytes(text: str) -> bool:
    """A ``data:`` address of encoded bytes (a picture, a file), never words."""
    return text.startswith("data:") and ";base64," in text[:256]


def masked(value: Any, forms: Sequence[str], *, persons_words: bool = False) -> Any:
    """``value`` with the words masked in every string but the fields that name, place or time
    a record and encoded bytes (see the module's note). In the person's own words (a message
    whose role is ``user``, a ``user_message`` record's payload, or all of ``value`` when
    ``persons_words``), the exact text goes wherever it is: that is where they wrote it. Provider
    state that holds the words is left out instead. The same object comes back when nothing
    holds them."""
    if not forms:
        return value
    return _masked(value, forms, key=None, naming=True, exact=persons_words)


def _masked(value: Any, forms: Sequence[str], *, key: Any, naming: bool, exact: bool) -> Any:
    if isinstance(value, str):
        if (naming and _names_record(key)) or _encoded_bytes(value):
            return value
        return _mask_words(value, forms, exact=exact)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        # Counts, sizes and times are numbers too, so a short value is looked for only in the
        # numbers a call was given or returned. A long one is no other number by chance.
        found = forms if not naming else [f for f in forms if not isinstance(f, _ChanceForm)]
        if not found or (naming and _names_record(key)):
            return value
        text = json.dumps(value)
        return value if mask_text(text, found) == text else MASK
    if isinstance(value, list):
        items = [_masked(item, forms, key=key, naming=naming, exact=exact) for item in value]
        return items if any(a is not b for a, b in zip(items, value, strict=True)) else value
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        changed = False
        holds_bytes = value.get("type") == "base64" or any(
            field in value for field in _MEDIA_TYPE_FIELDS
        )
        persons = exact or value.get("role") == "user"
        for field, item in value.items():
            if field in _PROVIDER_STATE_KEYS and holds(item, forms):
                changed = True
                continue
            if field == "data" and holds_bytes and isinstance(item, str):
                out[field] = item
                continue
            next_item = _masked(
                item,
                forms,
                key=field,
                naming=naming and not (field in _WORDS_FIELDS and isinstance(item, (dict, list))),
                exact=persons or (field == "payload" and value.get("type") == "user_message"),
            )
            changed = changed or next_item is not item
            out[field] = next_item
        return out if changed else value
    return value


def _persons_texts(value: Any, *, key: Any = None, persons: bool = False) -> Iterable[str]:
    """The texts the person wrote in ``value``: the same words ``masked`` treats as theirs."""
    if isinstance(value, str):
        if persons and not _names_record(key) and not _encoded_bytes(value):
            yield value
    elif isinstance(value, list):
        for item in value:
            yield from _persons_texts(item, key=key, persons=persons)
    elif isinstance(value, dict):
        theirs = persons or value.get("role") == "user"
        for field, item in value.items():
            if field not in _PROVIDER_STATE_KEYS:
                yield from _persons_texts(
                    item,
                    key=field,
                    persons=theirs or (field == "payload" and value.get("type") == "user_message"),
                )


def _written_alone(session: Any, forms: Sequence[str]) -> bool:
    """Whether the person wrote a short value on its own somewhere in the session's records or in
    the conversation the model is sent."""
    short = [form for form in forms if isinstance(form, _ChanceForm)]
    if not short:
        return False
    sources: list[Any] = []
    snapshot = getattr(getattr(session, "store", None), "events_snapshot", None)
    if callable(snapshot):
        sources.append(snapshot())
    messages = getattr(session, "messages", None)
    if isinstance(messages, list):
        sources.append(messages)
    return any(
        form in text and _mask_apart(text, form, MASK) != text
        for source in sources
        for text in _persons_texts(source)
        for form in short
    )


def masked_line(line: str, forms: Sequence[str]) -> str:
    """One JSON line of a log with the words masked (see ``masked``); a line that is not JSON
    has them masked as text. A line masking leaves as it was is kept byte for byte."""
    if not forms or not any(form in line for form in forms):
        return line
    body = line.rstrip("\r\n")
    ending = line[len(body) :]
    try:
        line.encode("utf-8")  # Bytes that are no text (``rewrite_file``) are no record either.
        record = json.loads(body)
    except (ValueError, RecursionError):
        return mask_text(line, forms, json.dumps(MASK)[1:-1])
    out = masked(record, forms)
    if out is record:
        return line
    return json.dumps(out, ensure_ascii=True) + ending


def rewrite_file(path: Path, change: Callable[[str], str]) -> bool:
    """Applies ``change`` to the file's text and replaces it in one rename; True when the file now
    holds the change (or needed none). Line ends and bytes that are no text stay as they were."""
    staging = path.with_name(f"{path.name}.hidden")
    try:
        text = path.read_bytes().decode("utf-8", "surrogateescape")
        new = change(text)
        if new == text:
            return True
        mode = stat.S_IMODE(path.stat().st_mode)
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(new.encode("utf-8", "surrogateescape"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(staging, mode)
        replace_file(staging, path)
        return True
    except (OSError, UnicodeError):
        try:
            staging.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def log_lines(text: str) -> list[str]:
    """The lines of a log with their ends. Only a line feed ends one: the other characters Python
    splits a text at can stand inside a record."""
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def masked_log_text(text: str, forms: Sequence[str]) -> str:
    return "".join(masked_line(line, forms) for line in log_lines(text))


def hide_in_files(root: Path | None, forms: Sequence[str], *, skip: Iterable[Path] = ()) -> bool:
    """Masks the words in every text file under ``root``; True when none holds them any more."""
    if root is None or not forms or not root.is_dir():
        return True
    skipped = {path.resolve() for path in skip}
    cleared = True
    for path in sorted(root.rglob("*")):
        try:
            if path.is_symlink() or not path.is_file() or path.resolve() in skipped:
                continue
            if path.stat().st_size > _LARGEST_SIDE_FILE:
                continue
            raw = path.read_bytes()
        except OSError:
            cleared = False
            continue
        if not any(form.encode("utf-8") in raw for form in forms):
            continue
        lines = path.suffix in {".jsonl", ".ndjson"}
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            if not lines:
                # Not text the session wrote: a picture or a document is not changed byte by byte.
                continue
        cleared = (
            rewrite_file(
                path,
                (lambda text: masked_log_text(text, forms))
                if lines
                else (lambda text: _masked_json_text(text, forms)),
            )
            and cleared
        )
    return cleared


def _masked_json_text(text: str, forms: Sequence[str]) -> str:
    try:
        record = json.loads(text)
    except ValueError:
        return mask_text(text, forms)
    out = masked(record, forms)
    if out is record:
        return text
    return _json_text(out, indent=2) + "\n"


def _hide_beside_log(session: Any, forms: Sequence[str]) -> bool:
    """Masks the words in the files the session keeps beside its log (long tool results, the
    history and notes of a shortened conversation)."""
    store = getattr(session, "store", None)
    root = getattr(store, "session_artifact_root", None)
    log = getattr(store, "path", None)
    return hide_in_files(Path(root) if root else None, forms, skip=[Path(log)] if log else ())


def _clear(
    session: Any, copies: Iterable[tuple[Callable[[Sequence[str]], bool], Sequence[str]]]
) -> bool:
    """Masks the words in each copy. A copy that could not be cleared (its file is in use, its
    database is busy) is kept with its words, for the next try (``forget_in_conversation``)."""
    left = []
    for copy, forms in copies:
        try:
            cleared = copy(forms) is True
        except Exception:
            # Reported, and tried again; never a reason to stop the turn.
            cleared = False
        if not cleared:
            left.append((copy, forms))
    held = getattr(session, "hidden_word_copies_left", None)
    if left or held:
        session.hidden_word_copies_left = [*(held or ()), *left]
    return not left


def hide(session: Any, value: Any) -> bool:
    """The host hid ``value`` in the person's conversation: it leaves the session's log and the
    files beside it now, and the conversation the model is sent when the turn ends. True when
    every stored copy is cleared; one that is not is tried again when the turn ends and when the
    session closes."""
    forms = spoken_forms(value)
    if not forms:
        return True
    # Hidden again in a later turn, the value no longer stands on its own anywhere: the earlier hide
    # says where the person wrote it. Known only while the session lives.
    alone_before = getattr(session, "hidden_alone_forms", None)
    if not isinstance(alone_before, set):
        alone_before = set()
        session.hidden_alone_forms = alone_before
    short = [form for form in forms if isinstance(form, _ChanceForm)]
    if any(form in alone_before for form in short) or _written_alone(session, forms):
        alone_before.update(str(form) for form in short)
        forms = tuple(_ApartForm(form) if isinstance(form, _ChanceForm) else form for form in forms)
    hide_when_turn_ends(session, forms)
    copies: list[Callable[[Sequence[str]], bool]] = []
    store = getattr(session, "store", None)
    if store is not None and hasattr(store, "hide_words"):
        copies += [store.hide_words, partial(_hide_beside_log, session)]
    copies += getattr(session, "hidden_word_keepers", None) or ()
    return _clear(session, [(copy, forms) for copy in copies])


# A helper's session is told of words hidden in its owl's chat while it works.
_PENDING = threading.Lock()


def hide_when_turn_ends(session: Any, forms: Sequence[str]) -> None:
    """The conversation the model is sent loses the words once the session's turn ends."""
    with _PENDING:
        pending = getattr(session, "hidden_word_forms", None) or ()
        session.hidden_word_forms = set(merged_forms(pending, forms))


def forget_in_conversation(session: Any) -> bool:
    """Masks every word hidden during the turn in the conversation the model is sent, and tries
    the copies a hide could not clear again. True when no copy is left with hidden words."""
    with _PENDING:
        pending = getattr(session, "hidden_word_forms", None)
        if pending:
            session.hidden_word_forms = set()
    copies = list(getattr(session, "hidden_word_copies_left", None) or ())
    if copies:
        session.hidden_word_copies_left = []
    if pending:
        forms = merged_forms(pending)
        messages = getattr(session, "messages", None)
        if isinstance(messages, list):
            messages[:] = [masked(message, forms) for message in messages]
        compactor = getattr(session, "conversation_compactor", None)
        state = getattr(compactor, "state", None)
        for field in ("summary", "pins"):
            if state is not None and hasattr(state, field):
                setattr(state, field, masked(getattr(state, field), forms))
        # A conversation shortened after the hide, in the same turn, was saved as the model was
        # sent it.
        copies.append((partial(_hide_beside_log, session), forms))
    return _clear(session, copies)
