"""What a standing "Don't ask again" may cover, for a host that keeps those choices itself.

Such a host (``owlTurn.permissions`` 1) shows every choice in its settings, so the engine keeps none:
an ``approval.requested`` names the action it is about (``permission``), and the host answers the ones
the person already decided. The label names the tool, never its arguments, so one choice covers later
calls of the same tool. ``to`` lists who a message goes to, for a choice about one person. A step
without a label asks every time, whatever the person chose elsewhere.
"""

from __future__ import annotations

import contextlib
import json
import re
import unicodedata
from collections.abc import Iterator, Mapping
from email.utils import getaddresses
from typing import Any

from ..approval_scope import SCOPE_EXACT_FILE_SET
from ..ide.protocol import REDACTED_PRIVATE_KEY, REDACTED_VALUE
from .owl_consent import consent_key
from .owl_turn import _public_text

#: Server name of the engine's own steps (a command, a file change), which are labelled one by one.
ENGINE_STEPS = "alysis"
_MAX_NAME_CHARS = 120
_ADDRESS_FIELDS = ("to", "cc", "bcc")
_ID = r"(?:_(?:ids?|numbers?))?"
#: The fields by which a call says who it goes to when that is no mail address: one named for the
#: recipient, or, in a call without one, the chat or the number its message lands in.
_RECIPIENT = re.compile(rf"(?:to|cc|bcc|recipients?)(?:_(?:phone|user|chat|channel))?{_ID}")
_PLACE = re.compile(rf"(?:chat|channel|conversation|room){_ID}|phone(?:_numbers?)?")
#: A day, a month or a time of day in figures. A field called "to" may hold where a period ends.
_TIME = r"(?:[01]?\d|2[0-4]):[0-5]\d(?::[0-6]\d(?:\.\d+)?)?\s*(?:Z|[+-]\d\d(?::?\d\d)?)?"
_WHEN = re.compile(
    rf"""(?:(?:(?P<year>\d{{4}})(?P<sep>[-/.])(?P<a>\d\d?)(?P=sep)(?P<b>\d\d?)
    |(?P<c>\d\d?)(?P<by>[-/.])(?P<d>\d\d?)(?P=by)(?P<last>\d{{4}}))(?:(?:T|\s+){_TIME})?
    |(?P<month_of>\d{{4}})-(?P<month>\d\d)
    |{_TIME})""",
    re.I | re.X,
)
#: No phone number has fewer figures.
_SHORTEST_PHONE_NUMBER = 1_000_000
#: Figures with only signs between them, and the "+" a phone number may start with.
_PLUS = r"(?<![\w+])\+\(?"
_FIGURES = re.compile(rf"(?:{_PLUS})?\d(?:[\W_]*\d)*")
#: What stands between two addresses of one entry. An address is what is left with an "@" inside it.
_BETWEEN = re.compile(r"""[\s<>,;:"()\[\]]+""")
#: What the engine knows an app's step can do that no standing choice covers.
_ASKS_ALWAYS = frozenset({"security", "purchase"})


def _name(value: Any, tool: str) -> str:
    text = _public_text(value) if isinstance(value, str) else ""
    text = " ".join(text.split()) or " ".join(re.sub(r"[_.\-]+", " ", tool).split())
    return text[:_MAX_NAME_CHARS].strip()


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or REDACTED_VALUE in value or REDACTED_PRIVATE_KEY in value:
        return ""
    return value if value and not re.search(r"[\s\x00-\x1f\x7f]", value) else ""


def is_address(recipient: str) -> bool:
    """Whether this is a mail address, not the name an app has for a chat, a number or a person."""
    return re.fullmatch(r"[^\s@:]+@[^\s@:]+", recipient) is not None


def same_recipient(recipient: str) -> str:
    """One spelling per recipient, the one the host compares by (its ``samePerson``), without the
    signs that don't show."""
    return "".join(
        sign
        for sign in unicodedata.normalize("NFC", recipient).lower()
        if not sign.isspace() and unicodedata.category(sign) not in ("Cc", "Cf")
    ).strip("'")


_ADDRESS = r"""(?:mailto:)?([^\s<>",;:()\[\]\\@]+@[^\s<>"',;:()\[\]\\@]+)"""
_PERSON = re.compile(
    rf"""\s*(?:(?:"[^"]*"\s*|[^"<>@,;\n]*)<\s*{_ADDRESS}\s*>|{_ADDRESS}(?:\s*\([^()@]*\))?)\s*""",
    re.I,
)
_BRACKETED = re.compile(rf"<\s*{_ADDRESS}\s*>", re.I)
_AMONG = re.compile(rf"""(?<![^\s<>",;:()\[\]\\@]){_ADDRESS}""", re.I)
_ALONE = re.compile(rf"""["'\s]*{_ADDRESS}["'\s]*""", re.I)


def _people(text: str) -> list[str]:
    """The addresses in a value that names people: one that holds nothing else, each with or without
    its person's name, or one line in which an address stands by itself or in <> among other parts
    ("Doe, John <j@x.org>", "a@x.org, Bob"). An address in a sentence is not someone written to."""
    found = _only_people(text)
    if found or "\n" in text.strip():
        return found
    if group := re.fullmatch(r"[^:]*:(.*);\s*", text):
        # A mail group: its name, then the people in it.
        text = group[1]
    alone = (match[1] for part in re.split(r"[,;]", text) if (match := _ALONE.fullmatch(part)))
    return [*(match[1] for match in _BRACKETED.finditer(text)), *alone]


def _only_people(text: str) -> list[str]:
    found: list[str] = []
    at = 0
    while at < len(text) and (person := _PERSON.match(text, at)):
        found.append(person[1] or person[2])
        at = person.end()
        while at < len(text) and (text[at] in ",;" or text[at].isspace()):
            at += 1
    return found if at == len(text) else []


def _opened(value: Any) -> Any:
    """Some apps take a whole request as text."""
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        with contextlib.suppress(ValueError, RecursionError):
            return json.loads(value)
    return value


def _named_anywhere(value: Any) -> Iterator[str]:
    value = _opened(value)
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _people(key)
            yield from _named_anywhere(item)
    elif isinstance(value, list):
        for item in value:
            # A list in a list is a row of a table, whose cells are what is written, not to whom.
            if not isinstance(item, list):
                yield from _named_anywhere(item)
    elif isinstance(value, str):
        yield from _people(value)


def _without_marks(text: str) -> str:
    """A text without the signs that don't show, such as those around a number copied from a page
    that is read from right to left."""
    return "".join(sign for sign in text if unicodedata.category(sign) != "Cf")


def _is_when(value: Any) -> bool:
    """Whether a value is a day or a time, or a period from one to another, and nothing else, which
    is nobody a message reaches."""
    if isinstance(value, dict):
        return bool(value) and all(map(_is_when, value.values()))
    if not isinstance(value, str):
        return False
    return all(map(_is_moment, re.split(r"\s[-–—]\s", _without_marks(value))))


def _is_moment(text: str) -> bool:
    if not (when := _WHEN.fullmatch(text.strip())):
        return False
    year = when["year"] or when["last"] or when["month_of"]
    if year is None:
        return True
    if when["month"]:
        low = high = int(when["month"])
    else:
        # Which one is the month depends on the country.
        low, high = sorted((int(when["a"] or when["c"]), int(when["b"] or when["d"])))
    return 1900 <= int(year) < 2200 and 1 <= low <= 12 and high <= 31


def _is_range(start: Any, end: Any) -> bool:
    """Whether two numbers are the ends of a range, not the phone numbers or the ids of two people."""
    return all(
        type(one) is float or (type(one) is int and abs(one) < _SHORTEST_PHONE_NUMBER)
        for one in (start, end)
    ) and (start <= end)


def _held(value: Any, fields: re.Pattern[str], inside: bool = False) -> Iterator[Any]:
    """What the call's fields of these names hold, at any depth; of an object there, its id."""
    value = _opened(value)
    if isinstance(value, dict):
        found = False
        for key, item in value.items():
            field = re.sub(r"(?<=[a-z\d])(?=[A-Z])|[\s.\-]+", "_", key).lower()
            if field == "to" and _is_range(value.get("from"), item):
                continue
            named = fields.fullmatch(field) is not None or (inside and field == "id")
            for one in _held(item, fields, named):
                found = True
                yield one
        if inside and value and not found:
            yield value
    elif isinstance(value, list):
        for item in value:
            yield from _held(item, fields, inside)
    elif inside and value not in (None, "") and not isinstance(value, bool):
        yield value


def _holds_a_number(text: str) -> bool:
    """Whether a text has a phone number in it, whatever stands around it: figures after a "+", or
    as many as a phone number has. An address or a date is none."""
    return any(
        not _is_when(figures)
        and (
            re.search(rf"{_PLUS}\d", figures)
            or sum(map(str.isdecimal, figures)) >= len(str(_SHORTEST_PHONE_NUMBER))
        )
        for figures in _FIGURES.findall(_AMONG.sub(" ", text))
    )


def _names(value: Any) -> list[str]:
    """Whom one such value names: by address, or else the way the app does, as a chat or a number.
    What names nobody that way counts whole, so that nobody the message reaches is left out."""
    if _is_when(value):
        return []
    people = [*_named_anywhere(value)]
    if not isinstance(value, str):
        return people or [json.dumps(value, ensure_ascii=False, sort_keys=True)]
    names = []
    for part in filter(None, map(str.strip, re.split(r"[,;\n]", _without_marks(value)))):
        if _is_when(part):
            continue
        number = re.fullmatch(r"\+?[\d\s().\-]*\d", part) is not None
        if number and re.search(r"^\+|\s", part):
            # One spelling per phone number.
            part = re.sub(r"[^\d+]", "", part)
        # Beside an address a name says whose it is, but a number is one more it goes to.
        if number or not people or _holds_a_number(part):
            names.append(part)
    return people + names


def _in_an_app(arguments: dict[str, Any]) -> Iterator[str]:
    """Everyone a call to an app the person connected may write to."""
    yield from _named_anywhere(arguments)
    if REDACTED_VALUE in json.dumps(arguments, ensure_ascii=False):
        # What was taken out may be an address.
        yield REDACTED_VALUE
    names = [name for value in _held(arguments, _RECIPIENT) for name in _names(value)]
    if not names:
        # An object without an id there is what a chat holds, not the chat.
        places = (value for value in _held(arguments, _PLACE) if not isinstance(value, dict))
        names = [name for value in places for name in _names(value)]
    yield from names


def addresses(arguments: dict[str, Any], metadata: Mapping[str, Any] | None = None) -> list[str]:
    """Everyone a call writes to, in one spelling per recipient.

    The mail reader gives nobody for an entry it finds odd ("a@x.org <b@y.org>"), while the program
    that sends may well read someone in it. So every address an entry shows counts, and an entry with
    more in it than can be told apart counts whole, as somebody nobody has chosen. Nobody is left out
    for a sign that doesn't show: without its people a message would look like one that goes to none.

    An app the person connected calls its fields what it likes, in any language and at any depth, so
    there every value that is an address counts, and one inside a longer text does not. Whoever has
    no mail address there (a chat, a phone number) is known only by a field that says so. What such
    an app says only reads writes to nobody. The account the call runs on is left out: writing to it
    reaches nobody else.
    """
    metadata = metadata or {}
    found: list[str] = []
    for field in _ADDRESS_FIELDS:
        value = arguments.get(field)
        values = value if isinstance(value, list) else [value]
        for item in values:
            if not isinstance(item, str):
                continue
            shown = [part for part in _BETWEEN.split(item) if "@" in part[1:-1]]
            people = [address for _, address in getaddresses([item])] + shown
            found += (one for one in map(same_recipient, people) if "@" in one)
            if item.count("@") > len(shown) or REDACTED_VALUE in item:
                # What looks like a password is taken out, and with it the address it is a part of.
                found.append(same_recipient(item))
    own: set[str] = set()
    app = any(metadata.get(key) is True for key in ("unverified_connector", "reviewed_connector"))
    if app and metadata.get("server_says_read_only") is not True:
        found += map(same_recipient, _in_an_app(arguments))
        context = metadata.get("connector_context")
        if isinstance(context, dict) and context.get("connector") == "Hub":
            # The app's title ends with the account's name.
            account = str(metadata.get("mcp_server_title") or "").rpartition(" · ")[2]
            own = {same_recipient(one) for one in _people(account)}
    return [one for one in dict.fromkeys(found) if one and one not in own]


def _asked_by(metadata: dict[str, Any]) -> str:
    review = metadata.get("approval_review")
    return _identifier(review.get("rule")) if isinstance(review, dict) else ""


def permission_label(
    owl_id: str, payload: dict[str, Any], arguments: dict[str, Any]
) -> dict[str, Any] | None:
    """The action a card is about, when the person may decide it once for later calls."""
    action, metadata = payload.get("action"), payload.get("metadata") or {}
    if not isinstance(action, dict) or not isinstance(metadata, dict):
        return None
    if action.get("kind") != "mcp":
        # The same command, or a change of the same files, and nothing like it: the key is a hash
        # of the exact step. A change is named by its files, never by the text that goes into them.
        key = consent_key(owl_id, payload)
        if not key:
            return None
        named: Any = payload.get("preview")
        if payload["scope"]["type"] == SCOPE_EXACT_FILE_SET:
            files = payload["scope"]["files"]
            if metadata.get("purpose") == "document_with_verification_files":
                # The other is the folder for its pictures, whose name tells nobody anything.
                files = [str(metadata.get("source_artifact") or files[0])]
            named = ", ".join(re.split(r"[\\/]", path)[-1] for path in files)
        name = _name(named, "")
        if not name:
            return None
        rule = _asked_by(metadata)
        return {
            "server": ENGINE_STEPS,
            "tool": key,
            "name": name,
            **({"rule": rule} if rule else {}),
        }
    identity = action.get("tool_identity")
    if not isinstance(identity, dict):
        return None
    server, tool = identity.get("mcp_server_id"), identity.get("mcp_tool_id")
    if metadata.get("mcp_call_through") is True:
        # A call through a server's call-through tool is the tool it names, never the door itself.
        tool = identity.get("mcp_called_tool")
        inner = arguments.get("arguments")
        arguments = inner if isinstance(inner, dict) else {}
    server, tool = _identifier(server), _identifier(tool)
    risk = metadata.get("connector_risk")
    if (
        not server
        or not tool
        or risk in _ASKS_ALWAYS
        # The person reads each new routine, and what a removal would forget.
        or "owl_schedule_preview" in metadata
        or (
            server == "agents"
            and tool == "memory_update"
            and arguments.get("action") in ("forget", "remove")
        )
    ):
        return None
    title = metadata.get("mcp_tool_title") if metadata.get("mcp_call_through") is not True else None
    app = _name(metadata.get("mcp_server_title"), "")
    to = addresses(arguments, metadata)
    # The host's own Email tools declare a send and a move destructive so that they ask. Neither
    # loses anything of the person's: a move can be undone, and a sent message keeps its copy.
    own_mail = server == "email" and metadata.get("unverified_connector") is not True
    irreversible = not own_mail and (
        risk == "destructive"
        or payload.get("destructive") is True
        or metadata.get("destructive") is True
    )
    return {
        "server": server,
        "tool": tool,
        "name": _name(title, tool),
        **({"app": app} if app else {}),
        **({"to": to} if to else {}),
        **({"irreversible": True} if irreversible else {}),
        # The person's own rule that sent the step to them, where the engine's reviewer decides.
        **({"rule": rule} if (rule := _asked_by(metadata)) else {}),
        # Asks at every approval level, also where the engine's reviewer decides about the rest.
        **({"everyTime": True} if metadata.get("always_ask_person") is True else {}),
    }
