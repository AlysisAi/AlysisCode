"""Where a person's words hold a key or a password, and where they only speak of one.

"password: Kalokairi2026!" holds one. "My wifi password: currently it is too easy" and a link that
ends in ?token=... don't. What decides is the shape of what follows the name, in any language: a
word that a sentence goes on after is part of the sentence. Letters mixed with digits or signs, or
a word that stands alone, are the password. An ordinary word in the middle of a sentence can't be
told from the sentence, so that is the one password this lets through.

Logs and reports use ``ide.protocol.redact_secrets`` instead, which hides more than it has to. Here
a wrong guess would lose what an owl says. Of what a person writes to an owl only a key is kept out
(``holds_key``). ``shared/alysis/private-text.ts`` in Owls judges by the same rules, and both are
held to the same examples (``tests/fixtures/private_text.json``). Change them together.
"""

from __future__ import annotations

import base64
import binascii
import re
import sys
from bisect import bisect
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from .github_tokens import GITHUB_TOKEN
from .ide import protocol

Span = tuple[int, int]

# Shapes that are a key wherever they stand, also inside a link.
_KEY = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"sk-[A-Za-z0-9_-]{12,}"
    r"|om[dg]_[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    r"|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|xai-[A-Za-z0-9_-]{20,}"
    r"|gsk_[A-Za-z0-9]{40,}"
    r"|csk-[A-Za-z0-9]{32,}"
    r"|LLM\|[0-9]{6,}\|[A-Za-z0-9_-]{16,}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|pypi-AgE[A-Za-z0-9_-]{82,}"
    rf"|{GITHUB_TOKEN}"
    r"|gl(?:pat|dt|rtr?)-[A-Za-z0-9_-]{20,}"
    r"|xox[abposr]-[A-Za-z0-9-]{20,}"
    r"|xapp-[0-9]-[A-Za-z0-9-]{20,}"
    r"|AIza[A-Za-z0-9_-]{30,}"
    r"|npm_[A-Za-z0-9]{20,}"
    r"|ntn_[A-Za-z0-9]{46}(?![A-Za-z0-9_-])"
    r"|pplx-[A-Za-z0-9]{48}(?![A-Za-z0-9_-])"
    r"|whsec_[A-Za-z0-9_-]{20,}"
    r"|SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])"
    r"|bak_[A-Za-z0-9_-]{20,}"
    r")"
)
_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|^PuTTY-User-Key-File-[0-9]+:",
    re.I | re.M,
)
_KEY_BLOCK_END = re.compile(
    r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|^Private-MAC:.*$", re.I | re.M
)
# The lines of a key that was cut off before its end.
_KEY_LINES = re.compile(
    r"[^\r\n]{0,40}(?:(?:\s|\\[nr]){1,8}(?:[A-Za-z0-9+/=]{20,}|[A-Za-z-]{2,40}: [^\r\n]{1,200})(?=\s|\\|$))+"
)
_USER_AND_PASSWORD = re.compile(
    r"[a-z][a-z0-9+.-]{0,31}://[^\s/:@'\"]{0,200}:([^\s/@'\"]{1,400})@", re.I
)
# A token can stand alone before the "@", as in https://<token>@github.com/org/repo.git.
_USER_TOKEN = re.compile(r"[a-z][a-z0-9+.-]{0,31}://([^\s/:@'\"]{16,400})@", re.I)

# A link often carries what lets its reader in: a sign-in token, or the name of the access key it
# was signed with. The link is what is being shared, so these count only outside one. A password,
# a secret or an API key in a link is still one. A link never holds a quote, a bracket or a bar
# as written (RFC 3986 escapes them), so one ends there: in {"url":"https://…","token":"…"} the
# token stands outside the link.
_LINK = re.compile(
    r"(?:[a-z][a-z0-9+.-]{1,31}://|www\.)[^\s\"'<>\\^`{|}，。、；！？「」]+"
    r"|(?:(?:[^\W_][\w-]{0,62}\.){1,8}[^\W\d_]{2,24}|localhost|\d{1,3}(?:\.\d{1,3}){3})(?::\d{1,5})?"
    r"[/?#][^\s\"'<>\\^`{|}，。、；！？「」]*",
    re.I,
)
# The part of a link's address that lets its reader in, by the names services give it. The app's
# contract for cards has the same ones (contracts/owls-turn-events/contract.mjs).
_LINK_WAY_IN = re.compile(
    r"([?&#;][A-Za-z0-9_.-]{0,40}(?:tokens?|jwt|sig|signatures?|auth|authorization|credentials?"
    r"|tickets?|access[_-]?key[_-]?id)=)[^&#;\s]{12,}",
    re.I,
)
_ACCESS_KEY = re.compile(r"(?<![A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_])")
_DOTTED = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_BASIC = re.compile(r"(?<![A-Za-z0-9_])basic\s+([A-Za-z0-9+/]{4,400}={0,2})", re.I)
_BEARER = re.compile(r"(?<![A-Za-z0-9_])bearer\s+(?=\S)", re.I)

# The names a key or a password goes by. People choose passwords, machines make keys and tokens.
_CHOSEN = r"passwords?|passwd|passcodes?|passphrases?|credentials?"
_NAME = re.compile(
    rf"(?P<chosen>{_CHOSEN})"
    r"|(?P<token>tokens?|authorization)"
    r"|(?P<key>secrets?|(?:api|access|private)[ _-]?keys?)"
    r"|(?P<suffix>(?<=[A-Za-z0-9])[_-]keys?(?==))",
    re.I,
)
_SIGN = re.compile(
    r"(?P<more>[A-Za-z0-9_.-]{0,40})(?P<marks>[\"'’”`*_)\]]{0,4})[^\S\r\n]{0,8}"
    r"(?:(?P<sign>[:=|：＝])[=>]?|(?<=[\"'])(?P<next>,)[^\S\r\n]{0,8}(?=[\"']))"
)
_WAY_IN = re.compile(
    r"(?:(?!secret|api|private).)*(?:tokens?|authorization|credentials?|access[ _-]?keys?)", re.I
)
_FLAG = re.compile(
    r"(?<![\w-])--(?:[a-z0-9]{1,30}-){0,6}"
    rf"(?:(?P<chosen>{_CHOSEN})|(?P<token>tokens?)|(?P<key>secrets?|(?:api|access|private)-?keys?))"
    r"[^\S\r\n]+(?=[^\s-])",
    re.I,
)
# "apiKey: string = ...": what stands before the second sign is a type.
_TYPE = re.compile(r"[^\S\r\n]*[\w.<>\[\]|&]{1,40}[^\S\r\n]*=(?![=>])")
# What stands in place of a value that is hidden already.
_HIDDEN = re.compile(r"[•*]+|<redacted(?:-private-key)?>|«redacted \d+ chars»")
# Markup that closes behind a name: <b>Password:</b> sunshine.
_TAGS = re.compile(
    r"[^\S\r\n]*(?:</[a-z][a-z0-9-]{0,15}>[^\S\r\n]*)+(?:<[a-z][^<>\r\n]{0,60}>[^\S\r\n]*)*", re.I
)
# A line of markup that Owls writes around a file, a picture, a quote or a pasted text:
# <attached-file path="…" />. A name before it has no value in it. HTML has no such names, so a
# page's own markup isn't meant.
_ATTACHED = re.compile(
    r"^<(?:[a-z]{1,20}(?:-[a-z]{1,20}){1,3} [a-z-]{1,30}=\"|!--[a-z]{1,20}:)", re.M
)
# A place to fill in: <your password>, {{ password }}, ${DB_PASSWORD}. And one already hidden.
_BLANK = re.compile(
    r"[^\S\r\n]{0,8}[\"'“”„‘’«»‹›「」『』(\[*`~_]{0,4}"
    r"(<[^\W\d][^<>\d\n:=]{0,60}>|[$#%]?\{\{?[ ]?[^\W\d][\w .-]{0,60}[ ]?\}\}?"
    r"|«redacted \d+ chars»|[•*]{3,})(?![\w$])"
)
# These are spaces to one of the two languages this is written in and not to the other.
_SAME_SPACES = str.maketrans({"\ufeff": "\u200b"} | dict.fromkeys("\x1c\x1d\x1e\x1f\x85", " "))
_LITERALS = frozenset({"none", "null", "nil", "undefined", "true", "false"})

# Scripts that put no space between words. A run of them is a sentence by itself, and what stands
# inside it in other letters is looked at by itself.
_UNSPACED = (
    "\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff"
    "\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff"
)
_WORD = re.compile(
    f"[{_UNSPACED}]{{1,200}}|[^\\s\ufeff\u200b\u2060|，。、；：！？{_UNSPACED}]{{1,200}}"
)
_OPENING = "\"'“”„‘’«»‹›「」『』(<[{*`~_"
_CLOSING = "\"'“”‘’«»‹›「」『』)>]}*`~_,;.:"
_ENDING = _CLOSING + "!?…"
_CLOSING_QUOTE = {
    '"': '"',
    "'": "'",
    "`": "`",
    "“": "”",
    "„": "“",
    "‘": "’",
    "«": "»",
    "‹": "›",
    "「": "」",
    "『": "』",
}
_STOPS = frozenset(".;!?。；！？")
_PARTS = re.compile(r"[-'’/&._·,]")
_MAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,200}\.[a-z]{2,24}", re.I)
# "25Dec", "10:30am", "100Mbps", and "ISO-9001" or "OPS-1234": numbers a sentence speaks of.
_MEASURE = re.compile(r"[$€£]?\d[\d.,:/-]{0,7}[^\W\d_]{1,4}")
_REFERENCE = re.compile(r"[^\W\d_]{1,10}-\d{1,6}")
_LINE_END = re.compile(r"[\r\n]")
_NEXT_LINE = re.compile(r"\s{1,40}")
_FENCE = re.compile(r"(?:```|~~~)")
_ITEM = re.compile(r"(?:[-*+•‣◦–]|\d{1,3}[.)])[^\S\r\n]+")
# "user:maria" is the next field, "10:30" and "https://..." are not.
_FIELD = re.compile(r"[^\W\d_][\w.-]*[:=](?!//)")
# Numbers and app passwords are often written in groups: 4821 0937, abcd efgh ijkl mnop.
_NUMBERS = re.compile(r"\d{2,}(?: \d{2,})+")
_GROUPS = re.compile(r"[A-Za-z0-9]{4,6}(?: [A-Za-z0-9]{4,6}){3,}(?![\w-])")
_WORD_AND_NUMBER = re.compile(r"[^\W\d_]{4,30} \d{2,8}(?![\w-])[!?*#$%]*")
# The line under the headings of a table.
_RULE = re.compile(
    r"^[^\S\r\n]*(?:\|[^\S\r\n]*)?(?::?-+:?[^\S\r\n]*\|[^\S\r\n]*)+(?::?-+:?[^\S\r\n]*)?\r?$",
    re.M,
)
_SPACE = re.compile(r"\s")
_LAST_WORD = re.compile(r"\s*\S*\Z")
_LINE = 200  # How much of a line is read after a name, and how many lines of a list.
_LINES = 50


@dataclass(slots=True)
class _Word:
    start: int
    end: int  # Without the marks that close a quote or a clause around it.
    core: str  # Without a last "!" or "?" either, which can belong to the sentence.
    raw: str
    next: str  # The character after it.

    @property
    def stops(self) -> bool:
        after = self.raw[self.raw.rfind(self.core) + len(self.core) :] + self.next
        return ".." not in after and not _STOPS.isdisjoint(after)

    @property
    def names(self) -> bool:
        """Whether it is the name of the next field, and not a key that ends in "=" as many do."""
        if self.raw.endswith((":", "=")):
            return not _made(self.core, 6 if self.raw.endswith("=") else 16)
        return self.next in ("：", "＝")

    @property
    def shape(self) -> str:
        """word, sentence, number, mixed (letters with digits or signs), or "" for only marks."""
        core = self.core
        if re.match(f"[{_UNSPACED}]", self.raw):
            return "sentence"
        letters = any(char.isalpha() for char in core)
        digits = any(char.isdecimal() for char in core)
        if not letters and not digits:
            return "mixed" if self.raw.isascii() and len(set(self.raw)) > 3 else ""
        if not letters:
            return "number"
        if digits or not all(
            _wordlike(part) for part in _PARTS.split(core.removeprefix("@")) if part
        ):
            return "mixed"
        return "" if len(core) > 3 and len(set(core.lower())) == 1 else "word"


def _wordlike(part: str) -> bool:
    """Letters as a word has them: "GitHub", not "xKcDqWzE"."""
    if len(part) > 30 or any(char.isascii() and not char.isalpha() for char in part):
        return False
    return sum(a.islower() and b.isupper() for a, b in zip(part, part[1:], strict=False)) < 3


def _made(core: str, least: int) -> bool:
    """Whether a machine made it, as keys and tokens are: not "GPT-4o" or "ERC20"."""
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", core) if part and not part.isdigit()]
    parts = [part for part in parts if any(map(str.isdigit, part)) or not _wordlike(part)]
    return (
        any(len(part) >= least for part in parts)
        or sum(len(part) > 3 for part in parts) > 1
        or bool(parts)
        and len(core) >= 32
    )


def _words(text: str, start: int, end: int) -> Iterator[_Word]:
    for match in _WORD.finditer(text, start):
        if match.start() >= end:
            return
        raw = match[0]
        left = len(raw) - len(raw.lstrip(_OPENING))
        value = raw[left:].rstrip(_CLOSING)
        at = match.start() + left
        yield _Word(
            at,
            at + len(value),
            raw[left:].rstrip(_ENDING),
            raw,
            text[match.end() : match.end() + 1],
        )


def _line_end(text: str, start: int) -> int:
    end = _LINE_END.search(text, start, start + _LINE)
    return end.start() if end else min(len(text), start + _LINE)


def _quoted(text: str, word: _Word, end: int) -> Span | None:
    """What stands between quotes, which can be several words."""
    before = text[word.start - 1 : word.start] if word.start else ""
    close = _CLOSING_QUOTE.get(before)
    at = text.find(close, word.start, end) if close else -1
    return (word.start, at) if at > word.start else None


def _sentence_goes_on(text: str, word: _Word, end: int, unfinished: bool) -> bool:
    if unfinished and end == len(text) and not _SPACE.search(text, word.end):
        return True
    if word.stops or word.names:
        return False
    for following in _words(text, word.end, end):
        raw = following.raw
        if not raw.strip(_CLOSING):
            continue
        if not {"|", "\t"}.isdisjoint(text[word.end : following.start]):
            return False  # The next cell of a table.
        if raw[0] in "([{=-–—" or following.names or _FIELD.match(raw):
            return False
        # A lone sign ends what was said: "sunshine / user", "sunshine -> wifi".
        return raw in ("&", "+") or any(char.isalnum() for char in raw)
    return unfinished and end == len(text)


def _in_parts(text: str, word: _Word, end: int, unfinished: bool) -> Span | None:
    """A password with spaces in it, where the shape of its parts tells it from a sentence."""
    if numbers := _NUMBERS.match(text, word.start, end):
        return numbers.span()
    if unfinished and end == len(text):
        return None
    groups = _GROUPS.match(text, word.start, end)
    if groups and len({len(part) for part in groups[0].split()}) > 1:
        groups = None
    whole = groups or _WORD_AND_NUMBER.match(text, word.start, end)
    return whole.span() if whole and _nothing_after(text, whole.end(), end) else None


def _nothing_after(text: str, at: int, end: int) -> bool:
    return not text[at:end].strip(_ENDING + " \t")


def _is_value(word: _Word, name: _Name, *, told: bool, alone: bool) -> bool:
    """Whether the first word after a name is its value. ``told`` as a program is told one, and
    ``alone`` when no sentence goes on after it."""
    core, shape, kind = word.core, word.shape, name.kind
    chosen = kind == "chosen"
    if shape == "word":
        if told and kind != "suffix":
            return core.lower() not in _LITERALS and len(core) >= (4 if chosen else 8)
        least = 4 if chosen else 8 if name.joined else 20
        return alone and len(core) >= least and (chosen or not _PARTS.search(core))
    if shape == "number":
        digits = sum(map(str.isdecimal, core))
        if kind in ("token", "suffix"):
            return digits >= 12
        return digits >= 4 and (alone or chosen and core.isdecimal())
    if shape == "mixed":
        if chosen:
            return len(word.raw) >= 6 or alone
        long = len(word.raw) >= 6 and kind != "suffix"
        return _made(core, 8) or long and (told or alone and kind == "key")
    return False


def _gives_away(word: _Word, chosen: bool) -> bool:
    """Whether a word is a password wherever it stands in a sentence: "now it is Kalokairi2026"."""
    core, shape = word.core, word.shape
    if shape == "number":
        return chosen and core.isdecimal() and len(core) >= 6
    return (
        shape == "mixed"
        and any(map(str.isdecimal, core))
        and not _MAIL.fullmatch(core)
        and not _MEASURE.fullmatch(core)
        and not (_REFERENCE.fullmatch(core) and core.upper() == core)
        and (len(core) >= 6 if chosen else _made(core, 12))
    )


def _still_open(text: str, word: _Word, end: int, sign: str) -> bool:
    """What is still being written can turn out to be the first group of a number, the first word
    in quotes, or a heading."""
    if sign == "|" and word.shape == "word":
        return True
    if end < len(text):
        return False
    if word.shape == "number" and not text[word.end :].strip("0123456789 \t\r\n"):
        return True
    return text[word.start - 1 : word.start] in _CLOSING_QUOTE and not _quoted(text, word, end)


def _values(
    text: str, name: _Name, *, before: int, linked: Callable[[int], bool], unfinished: bool
) -> list[Span]:
    """The keys and passwords that stand after their name.

    ``before`` is where the next name stands, which has values of its own, or something is
    attached. A word in a link is the link's.
    """
    start, sign, chosen = name.value, name.sign, name.kind == "chosen"

    def given_away(start: int, end: int) -> list[Span]:
        for word in _words(text, start, min(end, before)):
            if _gives_away(word, chosen) and not linked(word.start):
                return [(word.start, word.end)]
        return []

    if sign == ",":
        return given_away(start, start + 1)  # os.getenv("DB_PASSWORD", "Kalokairi2026!")
    if tags := _TAGS.match(text, start):
        start = tags.end()
        close = text.find("</", start, _line_end(text, start))
        if close >= 0:
            text, unfinished = text[:close], False
    typed = _TYPE.match(text, start) if sign in ":：" else None
    # A type stands apart from its "=", the end of a key doesn't.
    if typed and not _made(typed[0], 16 if typed[0][-2].isspace() else 6):
        start, sign = typed.end(), "="
    # DB_PASSWORD=sunshine is how a program is told, not how a sentence goes.
    told = sign in "=＝" and not text[start : start + 1].isspace()
    end = name.end or _line_end(text, start)
    empty = False
    # No further than the name's own line: what stands beyond it is never read as its value.
    while start < end and (blank := _BLANK.match(text, start)) and _is_blank(blank[1]):
        start, empty = blank.end(), True
    word = next((word for word in _words(text, start, end) if word.shape), None)
    if word is None:
        if empty or name.end:
            return []
        return _values_below(text, name, end, before, linked, given_away, unfinished)
    if empty or any(quote * 2 in text[start : word.start] for quote in "\"'"):
        return given_away(word.start, end)
    if word.names and not told:
        return given_away(word.end, end)  # "Password: wifi: Kalokairi2026"
    if unfinished and _still_open(text, word, end, sign):
        return []
    goes_on = _sentence_goes_on(text, word, end, unfinished)
    inside = linked(word.start) or _MAIL.fullmatch(word.core) and (goes_on or not chosen)
    if not inside:
        quoted = _quoted(text, word, end)
        if chosen and quoted and quoted[1] - quoted[0] >= 4:
            return [quoted]
        if chosen and (parts := _in_parts(text, word, end, unfinished)):
            return [parts]
        told = told or name.quoted and quoted is not None  # {"api_key": "sunshine"}
        if _is_value(word, name, told=told, alone=not goes_on):
            return [(word.start, word.end)]
    return given_away(word.end, end)


def _values_below(
    text: str,
    name: _Name,
    end: int,
    before: int,
    linked: Callable[[int], bool],
    given_away: Callable[[int, int], list[Span]],
    unfinished: bool,
) -> list[Span]:
    """What stands on the lines below a name: its value, or a list of them."""
    values: list[Span] = []
    items: list[Span | None] = []
    chosen = name.kind == "chosen"
    # "Passwords:" has one on each line below it, also where the lines aren't set in.
    several = chosen and name.label.rstrip()[-1] in "sS"
    for _ in range(_LINES):
        gap = _NEXT_LINE.match(text, end)
        if not gap or gap.end() >= before:
            break
        start = gap.end()
        if items and len(re.findall(r"\r\n|[\r\n]", gap[0])) > 1:
            break
        end = _line_end(text, start)
        if _FENCE.match(text, start):
            continue
        item = _ITEM.match(text, start)
        nested = item is not None or gap[0][-1] in " \t"
        listed = nested or several
        start = item.end() if item else start
        word = next((word for word in _words(text, start, end) if word.shape), None)
        if word is None:
            continue
        if items and not listed:
            break
        field = word.names
        if field and not listed:
            break  # The next field: this one was left empty.
        if field:
            word = next((word for word in _words(text, word.end, end) if word.shape), None)
            if word is None:
                items.append(None)
                continue
        goes_on = _sentence_goes_on(text, word, end, unfinished)
        alone = not goes_on and (word.shape != "word" or _nothing_after(text, word.end, end))
        span = word.start, word.end
        if linked(word.start) or not _is_value(word, name, told=False, alone=alone):
            values += given_away(word.start, end)
            items.append(None)
        elif nested and not field and word.shape == "word":
            items.append(span)  # One of several is an item of a list, one alone is the value.
        elif items and not nested and not field and word.shape == "word":
            items.append(None)
        else:
            values.append(span)
            items.append(None)
        if not listed:
            break
    if len(items) == 1 and items[0] and not unfinished and chosen:
        values.append(items[0])
    return values


def _is_blank(place: str) -> bool:
    """<your password>, <PASSWORD> and ${WIFI} ask for one. "<sunshine>" can be one in brackets."""
    named = place.strip("<{ }>")
    hidden = _HIDDEN.fullmatch(place) is not None
    return place[0] != "<" or hidden or " " in named or named.isupper() or bool(_NAME.search(named))


@dataclass(slots=True)
class _Name:
    start: int
    label: str
    kind: str
    sign: str
    value: int  # Where its value can begin.
    quoted: bool = False
    joined: bool = False  # client_secret and api_key are how a setting is written.
    end: int = 0  # Where the cell of a table ends that holds its value.


def _names(text: str) -> list[_Name]:
    """The names of keys and passwords that something is said or set for."""
    names = [
        _Name(match.start(), match[0], match.lastgroup or "", " ", match.end())
        for match in _FLAG.finditer(text)
    ]
    headings, cells = _table_names(text)
    last: _Name | None = None
    for match in _NAME.finditer(text):
        sign = _SIGN.match(text, match.end())
        more = sign["more"] if sign else ""
        # "password_hash" and "secretKey" name one. "Secretary" and "tokenization" don't.
        if not sign or more[:1].isalpha() and (more[0].islower() or match[0].isupper()):
            continue
        start, kind = match.start(), match.lastgroup or ""
        if sign["sign"] == "|" and _within(headings, start):
            continue
        if last and last.value == sign.end():
            # The last word of a name says what it is: password_reset_token is a token.
            start = last.start
            kind = last.kind if kind == "suffix" else kind
            names.pop()
        last = _Name(
            start,
            text[start : match.end()],
            kind,
            sign["sign"] or ",",
            sign.end(),
            quoted=sign["marks"][:1] in ('"', "'"),
            joined="_" in text[max(0, start - 1) : sign.start("marks")],
        )
        names.append(last)
    return sorted(names + cells, key=lambda name: name.start)


def _table_names(text: str) -> tuple[list[Span], list[_Name]]:
    """The heading rows of tables, and each cell that stands under the name of a key or password."""
    headings: list[Span] = []
    names: list[_Name] = []
    rules = list(_RULE.finditer(text))
    tops = [text.rfind("\n", 0, max(rule.start() - 1, 0)) + 1 for rule in rules]
    for rule, top, last in zip(rules, tops, [*tops, len(text)][1:], strict=True):
        above = rule.start() - 1
        if above < 0 or "|" not in text[top:above]:
            continue
        headings.append((top, above))
        columns = {}
        for column, (start, end) in enumerate(_cells(text, top, above)):
            heading = text[start:end].partition("(")[0].strip(_ENDING + _OPENING + " \t\r")
            named = [match for match in _NAME.finditer(heading) if match.end() == len(heading)]
            if named:
                columns[column] = named[-1]
        at = rule.end() + 1
        while columns and at < last:
            bottom = text.find("\n", at)
            bottom = len(text) if bottom < 0 else bottom
            if "|" not in text[at:bottom]:
                break
            for column, (start, end) in enumerate(_cells(text, at, bottom)):
                if start < end and (named := columns.get(column)):
                    kind = named.lastgroup or ""
                    names.append(_Name(start, named[0], kind, "|", start, end=end))
            at = bottom + 1
    return headings, names


def _cells(text: str, start: int, end: int) -> Iterator[Span]:
    """The cells of a table's row, without the bars at its ends."""
    row = text[start:end]
    start += len(row) - len(row.lstrip())
    end = start + len(row.strip())
    start += text.startswith("|", start)
    end -= start < end and text[end - 1] == "|"
    for cell in text[start:end].split("|"):
        yield start, start + len(cell)
        start += len(cell) + 1


def _within(spans: list[Span], place: int) -> bool:
    at = bisect(spans, (place, sys.maxsize))
    return at > 0 and place < spans[at - 1][1]


def _is_key(run: str) -> bool:
    """Not every "sk-" is a key: a page in Slovak has addresses that begin with one."""
    return (
        not run.startswith("sk-")
        or _made(run, 12)
        or any(len(part) >= 16 for part in re.split(r"[-_]", run))
    )


def _is_signed(run: str) -> bool:
    """A signed token: a header, what it says and its signature, joined by dots."""
    parts = run.split(".")[:3]
    if len(parts) < 3:
        return False
    if parts[0].startswith("eyJ"):
        return all(len(part) >= 8 for part in parts)
    return all(len(part) >= 20 for part in parts) and any(map(str.isdigit, run))


def _is_user_and_password(encoded: str) -> bool:
    try:
        said = base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True).decode()
    except (binascii.Error, ValueError):
        return False
    return ":" in said and said.isprintable()


def private_spans(
    text: str,
    *,
    unfinished: bool = False,
    named: bool = True,
    secrets: Iterable[str] | None = None,
) -> list[Span]:
    """Where ``text`` holds a key or a password, in order and apart from each other.

    ``unfinished`` says that more is being written, so that a last word isn't taken for one that
    stands alone. ``named`` counts what stands behind the name of one, as in "password: ...": without
    it only what is a key by its own shape does.
    """
    spans: list[Span] = []
    for value in protocol._env_secret_values() if secrets is None else secrets:
        at = text.find(value)
        while at >= 0:
            spans.append((at, at + len(value)))
            at = text.find(value, at + len(value))
    text = text.translate(_SAME_SPACES)
    spans += [match.span() for match in _KEY.finditer(text) if _is_key(match[0])]
    spans += [match.span(1) for match in _USER_AND_PASSWORD.finditer(text)]
    spans += [match.span(1) for match in _USER_TOKEN.finditer(text) if _made(match[1], 16)]
    at, closed = 0, True
    while block := _KEY_BLOCK.search(text, at):
        cut = _KEY_LINES.match(text, block.end())
        close = _KEY_BLOCK_END.search(text, block.end()) if closed else None
        closed = close is not None  # Where none closes, none closes further on.
        close = close or cut
        at = close.end() if close else block.end()
        if close and not (unfinished and close is cut and _LAST_WORD.match(text, at)):
            spans.append((block.start(), at))

    links = [match.span() for match in _LINK.finditer(text)]

    def linked(place: int) -> bool:
        return _within(links, place)

    def outside(place: int) -> bool:
        return False

    # Where a link's reader finds its way in. Outside a link the same is a key.
    ways_in = [match.span() for match in _ACCESS_KEY.finditer(text)]
    ways_in += [run.span() for run in _DOTTED.finditer(text) if _is_signed(run[0])]
    spans += [way for way in ways_in if not linked(way[0])]
    spans += [match.span(1) for match in _BASIC.finditer(text) if _is_user_and_password(match[1])]
    for match in _BEARER.finditer(text):
        word = next(_words(text, match.end(), match.end() + 1), None)
        if word and word.shape == "mixed" and _made(word.core, 8):
            spans.append((word.start, word.end))
    names = _names(text) if named else []
    attached = [match.start() for match in _ATTACHED.finditer(text)]
    until = 0
    for index, name in enumerate(names):
        if name.start < until or linked(name.start) and _WAY_IN.fullmatch(name.label):
            continue
        before = names[index + 1].start if index + 1 < len(names) else len(text)
        ahead = bisect(attached, name.start)
        before = min([before, *attached[ahead : ahead + 1]])
        # What a name inside a link is set to stands in the link as well.
        elsewhere = outside if linked(name.start) else linked
        for start, end in _values(
            text, name, before=before, linked=elsewhere, unfinished=unfinished
        ):
            until = max(until, end)
            if linked(start) and "&" in text[start:end]:
                end = text.index("&", start)
            if start < end:
                spans.append((start, end))
    hidden = [match.span() for match in _HIDDEN.finditer(text)]
    apart: list[Span] = []
    for start, end in sorted(spans):
        if _within(hidden, start) and _within(hidden, end - 1):
            continue
        if apart and start <= apart[-1][1]:
            apart[-1] = (apart[-1][0], max(end, apart[-1][1]))
        else:
            apart.append((start, end))
    return apart


def holds_private_text(text: str, *, secrets: Iterable[str] | None = None) -> bool:
    """``secrets`` are the values of the environment's own keys, from a caller with many texts:
    reading them for each takes most of the time."""
    return bool(private_spans(text, secrets=secrets))


def without_ways_in(text: str) -> str:
    """``text`` with what lets a link's reader in taken out of each link."""
    return _LINK.sub(lambda link: _LINK_WAY_IN.sub(r"\1", link[0]), text)


def holds_private_link(text: str) -> bool:
    """Whether a link in ``text`` opens something for whoever has it."""
    # A value that is hidden by now was one too. The signs around its mark would end the link.
    text = text.replace(protocol.REDACTED_VALUE, "•" * 12)
    return any(_LINK_WAY_IN.search(link[0]) for link in _LINK.finditer(text))


def holds_key(text: str) -> bool:
    """Whether a person's message holds what is a key wherever it stands.

    A password is no such thing. Whoever writes one in a chat wants it used, and no list of names
    finds it in every language: the owl hides it in the chat once it has used it.
    """
    return bool(private_spans(text, named=False))


def without_private_text(text: str, *, named: bool = True) -> str:
    """``text`` with its keys and passwords hidden, and everything else as it was written.

    Hiding one can leave another behind its name, so it is read again until there is none.
    """
    while spans := private_spans(text, named=named):
        parts: list[str] = []
        at = 0
        for start, end in spans:
            parts += [text[at:start], protocol.REDACTED_VALUE]
            at = end
        text = "".join([*parts, text[at:]])
    return text
