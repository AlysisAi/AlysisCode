"""Which values in a text have a name, and which of them it calls a key.

The text can be a whole file of settings, a part of one, or what a tool call would write: .env,
INI, YAML, TOML, JSON, or prose with a password in it. So no parser of one format reads it. It is
taken for a tree of names and values, and what can't be told apart counts as a value without a
name.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from .sensitive_output import is_section, looks_like_a_key, names_a_key

# The word can stand anywhere in a name: SECRET_KEY_BASE, DB_PASS_PROD, PASSWORD_HASH.
_KEY_WORD = re.compile(
    r"(?:pass(?:word|wd|phrase|code)|pwd|secret|credential)s?$|(?:token|key|jwt)$"
    r"|^(?:pass|pin|pw|auth|salt|otp|totp)$",
    re.I,
)
# What a name ends in that tells about a key and holds none: TOKEN_LIMIT, PASSWORD_FILE, AUTH_TYPE.
_ABOUT_A_KEY = re.compile(
    r"algorithm|attempts|column|count|days|dir(?:ectory)?|enabled|endpoint|file|folder|host|hours"
    r"|in|length|limit|max|method|min|minutes|mode|name|path|port|provider|required|rounds"
    r"|seconds|server|size|timeout|ttl|type|ur[il]",
    re.I,
)
_NAME_PARTS = re.compile(r"[\W\d_]+|(?<=[a-z])(?=[A-Z])")
_PLAIN_NAME = re.compile(r"[\w.-]+")
_BEFORE_A_NAME = re.compile(r"[\s#;-]*(?:(?:export|set|env)\s)?\s*", re.I)
_REMARK = ("#", ";", "//")
_MOST_LEVELS = 100
_ITEM = re.compile(r"-(?:\s+|$)")
#: "name: value", 'name = "value"' and '"name":"value"'. A colon inside a word separates nothing.
_SETTING = re.compile(
    r"(?P<name>(?:\"(?:\\.|[^\"\\])*\"|'[^']*')\s*|[^\s\"'\[\]{}=:][^=:]*(?::(?!\s|$)[^=:]*)*?)"
    r"(?P<sign>=>|=|(?<=[\"']):|:(?=\s|$))\s*(?P<value>.*)",
    re.S,
)
_BLOCK = re.compile(r"[|>][+-]?\d*[+-]?(?:\s+#.*)?")
_BETWEEN = r"=>?|:(?=[\s\"'\[{]|$)"
_FLOW = re.compile(
    rf"(?P<text>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|(?:(?!{_BETWEEN})[^\s\[\]{{}},\"'])+"
    rf"(?:[ \t]+(?:(?!{_BETWEEN})[^\s\[\]{{}},\"'])+)*)\s*(?P<named>{_BETWEEN})?|(?P<sign>[\[\]{{}},])"
)

#: Names with their values in the order they stand in. An entry of a list has no name.
Tree = list[tuple[str | None, "str | Tree"]]


def calls_a_key(name: str) -> bool:
    """Whether a name says that what it names is secret."""
    name = _BEFORE_A_NAME.sub("", name, count=1).strip(" \t\r\n\"'`*_")
    if names_a_key(name):
        return True
    parts = [part for part in _NAME_PARTS.split(name) if part]
    return (
        bool(parts)
        and not re.search(r"\s", name)
        and any(map(_KEY_WORD.search, parts))
        and not _ABOUT_A_KEY.fullmatch(parts[-1])
    )


def line_names_a_key(line: str) -> bool:
    """Whether a line of a settings file holds a key by the name it begins with."""
    if names_a_key(line):
        return True
    # "# Auth: see README" is a remark, and "#API_AUTH=abc" a setting that is switched off.
    signs = "=" if line.lstrip().startswith(("#", ";")) else "[=:]"
    name, separated, _value = re.sub(signs, "\n", line, count=1).partition("\n")
    return bool(separated) and calls_a_key(name)


def keys_by_place(text: str) -> Iterator[str]:
    """The values in a file of settings that are keys: those without a name, and those that a name
    calls one, be it their own, that of the list or table they stand in, or one written beside
    them ("name: DB_PASSWORD", "value: abc")."""
    yield from _keys_in(_tree_of(text), calls_a_key)
    yield from _cells_beside_a_name(text)


def _keys_in(
    tree: Tree,
    calls: Callable[[str], bool],
    *,
    is_named: bool = False,
    is_key: bool = False,
    is_entry: bool = False,
) -> Iterator[str]:
    beside = None if is_key else _names_what_stands_beside(tree, calls, is_entry)
    for name, value in tree:
        named = is_named or name is not None
        key = is_key or (name is not None and calls(name)) or beside not in (None, value)
        if isinstance(value, list):
            yield from _keys_in(value, calls, is_named=named, is_key=key, is_entry=name is None)
        elif key or not named:
            yield value


def _names_what_stands_beside(
    tree: Tree, calls: Callable[[str], bool], is_entry: bool
) -> str | None:
    """The value that names a key in a record such as ``{"name": "DB_PASSWORD", "value": …}``.

    One word such as "token" can be anything, so it counts in an entry of a list or a pair. In
    ``{"host": "db1", "password": "secret"}`` it is the password itself."""
    is_pair = len({name for name, _ in tree}) == 2
    for name, value in tree:
        if name is None or isinstance(value, list):
            continue
        if _PLAIN_NAME.fullmatch(value) and calls(value):
            parts = [part for part in _NAME_PARTS.split(value) if part]
            if is_entry or len(parts) > 1 or (is_pair and not calls(name)):
                return value
    return None


def values_of_json(text: str) -> list[str] | None:
    """Every value in a text that is JSON as a whole, or None for any other text."""
    tree = _tree_of_json(text)
    return None if tree is None else list(_leaves(tree))


def named_keys_of_json(text: str) -> list[str] | None:
    """The values that a name calls keys in a text that is JSON, or None for any other text."""
    tree = _tree_of_json(text)
    return None if tree is None else list(_keys_in(tree, calls_a_key, is_named=True))


def _leaves(tree: Tree) -> Iterator[str]:
    for _name, value in tree:
        if isinstance(value, list):
            yield from _leaves(value)
        else:
            yield value


def _tree_of(text: str) -> Tree:
    tree = _tree_of_json(text)
    return _Lines().read(text) if tree is None else tree


def _tree_of_json(text: str) -> Tree | None:
    try:
        # As it is written: 007 and 1.50 are no other numbers.
        read = json.loads(text, parse_int=str, parse_float=str, object_pairs_hook=_Object)
        return _tree_from(read) if isinstance(read, _Object | list) else None
    except (ValueError, RecursionError):
        return None


class _Object(tuple[tuple[str, Any], ...]):
    """An object of a JSON file. The same name can stand in it twice, each time with a value."""


def _tree_from(value: Any, depth: int = 0) -> Tree:
    if depth > _MOST_LEVELS:
        raise RecursionError("nested too deep to be a file of settings")
    if isinstance(value, _Object):
        pairs: Iterable[tuple[Any, Any]] = value
    else:
        pairs = value.items() if isinstance(value, dict) else ((None, item) for item in value)
    return [
        (
            None if name is None else str(name),
            _tree_from(item, depth + 1) if isinstance(item, dict | list | tuple) else str(item),
        )
        for name, item in pairs
        if item is not None and not isinstance(item, bool)
    ]


@dataclass(slots=True)
class _Open:
    """A name, a section or an entry of a list whose values may follow in the next lines."""

    indent: int
    tree: Tree
    is_item: bool = False
    #: The lines of a block ("password: |") hold no names.
    is_text: bool = False


class _Lines:
    """Reads a text line by line. What stands further in belongs to the name above it."""

    def __init__(self) -> None:
        self.tree: Tree = []
        self.open: list[_Open] = [_Open(-2, self.tree)]
        # The lists and tables in brackets that aren't closed yet.
        self.brackets: list[Tree] = []

    def read(self, text: str) -> Tree:
        for line in text.splitlines():
            if not any(map(str.isalnum, line)):
                if line.strip().startswith("---"):
                    del self.open[1:]
                if self.brackets:
                    self._flow(line)
            elif self.brackets:
                self._flow(line)
            else:
                self._line(line)
        return self.tree

    def _line(self, line: str) -> None:
        content = line.strip()
        indent = len(line) - len(line.lstrip())
        if self.open[-1].is_text:
            if indent > self.open[-1].indent:
                self.open[-1].tree.append((None, content))
                return
            self.open.pop()
        if is_section(content) and not any(0 <= name.indent < indent for name in self.open):
            del self.open[1:]
            self._opens(content.strip("[] \t"), _Open(-1, []))
            return
        is_remark = content.startswith(_REMARK)
        while item := _ITEM.match(content):
            while self.open[-1].indent > indent or (
                self.open[-1].indent == indent and self.open[-1].is_item
            ):
                self.open.pop()
            self._opens(None, _Open(indent, [], is_item=True))
            indent += item.end()
            content = content[item.end() :]
        while self.open[-1].indent >= indent:
            self.open.pop()
        setting = _SETTING.fullmatch(content)
        if setting is None or _ends_like_a_key(content):
            if content[:1] in ("[", "{"):
                self._flow(content)
            elif content and not is_remark:
                self.open[-1].tree.append((None, content))
            return
        name, value = setting["name"].strip().strip("\"'"), setting["value"].strip()
        if content.startswith(("#", ";")) and not line_names_a_key(content):
            name = "#"
        around = self.open[-1].tree
        if not value or _BLOCK.fullmatch(value):
            if not is_remark:
                self._opens(name, _Open(indent, [], is_text=bool(value)))
        elif around is self.tree and setting["sign"] == "=":
            # Each line of a .env file is a setting for itself, and no part of a record.
            around.append((name, [(None, value)]))
        else:
            around.append((name, value))
        if value[:1] in ("[", "{"):  # A password can begin with a bracket as well.
            inside: Tree = []
            around.append((name, inside))
            self._flow(value, inside)

    def _opens(self, name: str | None, opened: _Open) -> None:
        self.open[-1].tree.append((name, opened.tree))
        self.open.append(opened)

    def _flow(self, line: str, inside: Tree | None = None) -> None:
        """Lists and tables in brackets, as JSON, YAML and TOML write them."""
        starts = not self.brackets
        around = self.open[-1].tree if inside is None else inside
        name: str | None = None
        for token in _FLOW.finditer(line):
            tree = self.brackets[-1] if self.brackets else around
            if token["sign"]:
                if token["sign"] in "[{":
                    # Past this depth all of it stands together.
                    opened: Tree = [] if len(self.brackets) < _MOST_LEVELS else tree
                    if opened is not tree:
                        tree.append((name, opened))
                    self.brackets.append(opened)
                elif token["sign"] in "]}" and self.brackets:
                    self.brackets.pop()
                name = None
            elif token["named"]:
                name = token["text"].strip("\"'")
            else:
                tree.append((name, _plain(token["text"])))
                name = None
        if name is not None and self.brackets:
            self.brackets[-1].append((name, ""))
        if starts and not line.rstrip().endswith(("[", "{", ",")):
            self.brackets.clear()


def _plain(text: str) -> str:
    if text[:1] == '"':
        try:
            return str(json.loads(text))
        except ValueError:
            pass
    return text.strip("\"'")


def _ends_like_a_key(content: str) -> bool:
    """Whether an "=" at the end only fills up a key: "U29tbWVyMjAyNCE="."""
    return content.endswith("=") and any(
        map(looks_like_a_key, re.split(r"[\W_]+", content.rstrip("=")))
    )


_ROW = re.compile(r"\s*\|.*\|\s*")
_COLUMN = re.compile(r"[\w .-]+")
_MARKS = " \t\"'`*"


def _cells_beside_a_name(text: str) -> Iterator[str]:
    """The cells of a table that stand below a name that calls them a key, or behind it in a row:
    of a table in Markdown, and of lines such as "user,password"."""
    columns: list[int] = []
    sign, width = "", 0
    for line in text.splitlines():
        is_row = _ROW.fullmatch(line) is not None
        if width and (line.count(sign) != width or is_row != (sign == "|")):
            columns, width = [], 0
        if not width:
            sign = "|" if is_row else next((sign for sign in "\t;," if sign in line), "")
        if not sign:
            continue
        cells = [cell.strip(_MARKS) for cell in line.split(sign)]
        named = [n for n, cell in enumerate(cells) if _COLUMN.fullmatch(cell) and calls_a_key(cell)]
        if columns:
            yield from (cells[column] for column in columns)
        elif named:
            columns, width = named, line.count(sign)
        if is_row and named:
            yield from cells[named[0] + 1 :]


# What may stand between a name and its value: **Password:** `abc`, <password>abc.
_OPENING = r"[ \t\"'`*_(\[{<\\-]"
_WORD = r"[^\W\d_]+"
_A_NAME = re.compile(r"[\w.-]*\w")
_WORDS_LOOKED_AT = 8
_BEHIND_A_NAME = tuple(
    map(
        re.compile,
        (
            # password="abc", DB_PASSWORD: `abc`, ${DB_PASSWORD:-abc}
            rf"[\"'`*_)\]\\]*\s?(?:[!=:]{{1,3}}>?|->|\|\||\?\?|[：＝→]){_OPENING}{{0,8}}",
            r">[\"']?",
            # password: str = "abc"
            r"\s*:\s*[\w.\[\]| ?]{1,40}=\s*[\"'`]{0,3}",
        ),
    )
)
# password "abc", put("password", "abc"), sshpass -p abc
_RIGHT_BEHIND = re.compile(r"[^\w\n.;!?$%|&<>}]{1,6}(?:p[ \t\"']{1,2})?")
# The password is abc. / Password for the shop: abc
_BEHIND_A_PHRASE = tuple(
    map(
        re.compile,
        (
            rf"[\"'`*_]{{0,3}}[ \t]{{1,2}}{_WORD}[ \t]{{1,2}}[\"'`*_]{{0,3}}",
            rf"(?:[ \t\"'`*()]{{1,4}}{_WORD}){{1,5}}[\"'`*_)]{{0,4}}\s?(?:[=:]>?|[：＝→])"
            rf"{_OPENING}{{0,8}}",
        ),
    )
)
# The value has the next line for itself: under "password:", or under a heading.
_ABOVE = re.compile(
    r"(?:(?P<name>[\w.-]*\w)[\"'`*_)\]]*\s?[=:：][\"'`*_]*|(?:\A|\n)#+[^\n]*?(?P<head>[\w.-]*\w)[ \t*`_]*)"
    r"\n[\s\"'`*-]*\Z"
)
_ALONE = re.compile(r"[ \t\"'`*,]*(?:\n|\Z)")
_PASSWORD_SWITCH = re.compile(r"(?<![\w-])-p[\"']?\Z")
_SIGN_IN = re.compile(r"://[^\s@/:]*:\Z")
# curl -u anna:abc
_SIGN_IN_SWITCH = re.compile(r"(?<!\S)--?[\w-]+[ =][\"']?[^\s:\"'/]+:\Z")
_AS_FAR_AS = 200


def written_as_keys(words: Collection[str], arguments: Any, texts: Collection[str]) -> set[str]:
    """Those of the words that a call passes on as the value of a name that calls it a key.

    A password can be an everyday word. Elsewhere it is only that word, such as the name of an
    image: "postgres:16"."""

    def calls(name: str) -> bool:
        # "if user.password:" is code, and no name for what stands below.
        return not re.search(r"\s", name) and calls_a_key(name)

    values: set[str] = set()
    # What a tool calls its arguments says nothing about the one beside it.
    trees = [[pair] for pair in _tree_from(arguments)] if isinstance(arguments, dict) else []
    for tree in (*trees, *map(_tree_of, texts)):
        values.update(_keys_in(tree, calls, is_named=True))
    for text in texts:
        values.update(_cells_beside_a_name(text))
    values = {re.split(r"\s#", value, maxsplit=1)[0].strip(_MARKS + ",;") for value in values}
    return {
        word
        for word in words
        if word in values or any(_stands_behind_a_name(word, text) for text in texts)
    }


def _stands_behind_a_name(word: str, text: str) -> bool:
    for match in re.finditer(re.escape(word), text):
        start, end = match.span()
        if not _is_whole(text, end):
            continue
        before = _with_spaces(text[max(0, start - _AS_FAR_AS) : start])
        after = text[end : end + _AS_FAR_AS]
        if (
            _PASSWORD_SWITCH.search(before)
            or (after.startswith("@") and _SIGN_IN.search(before))
            or (after[:1] in ("", "'", '"', " ", "\n") and _SIGN_IN_SWITCH.search(before))
        ):
            return True
        if any(
            _is_named_by(name, before) for name in deque(_A_NAME.finditer(before), _WORDS_LOOKED_AT)
        ):
            return True
        above = _ABOVE.search(before) if _ALONE.match(after) else None
        if above and _ends_in_a_key_name(above["name"] or above["head"]):
            return True
    return False


def _is_named_by(name: re.Match[str], before: str) -> bool:
    between = before[name.end() :]
    if any(pattern.fullmatch(between) for pattern in _BEHIND_A_NAME):
        return _ends_in_a_key_name(name[0])
    if before[: name.start()].endswith(("$", "${", "%", ":")):
        return False  # A variable: "PGPASSWORD=$DB_PASSWORD postgres".
    if _RIGHT_BEHIND.fullmatch(between):
        return _ends_in_a_key_name(name[0])
    return any(p.fullmatch(between) for p in _BEHIND_A_PHRASE) and calls_a_key(name[0])


def _ends_in_a_key_name(name: str) -> bool:
    # "Passwort" and "sshpass" are such names too.
    return calls_a_key(name) or "pass" in _NAME_PARTS.split(name)[-1].casefold()


def _is_whole(text: str, end: int) -> bool:
    """Whether a word ends here, and is no part of a longer one such as "postgres:16"."""
    after = text[end : end + 2]
    if after[:1] in tuple("-./:@") and after[:1]:
        return after[0] == "@" or not (len(after) == 2 and (after[1].isalnum() or after[1] == "_"))
    return not after or not (_joins(text[end - 1]) and _joins(after[0]))


def _joins(sign: str) -> bool:
    """Whether a sign makes one word with the next. Scripts without capital letters, such as
    Chinese, may write a word right behind another."""
    return sign == "_" or (sign.isalnum() and not _has_no_case(sign))


def _has_no_case(sign: str) -> bool:
    return sign.isalpha() and sign.lower() == sign.upper()


def _with_spaces(text: str) -> str:
    """The text with a space where a script without capital letters meets another one."""
    signs: list[str] = []
    for before, sign in zip(" " + text, text, strict=False):
        if before.isalnum() and sign.isalnum() and _has_no_case(before) != _has_no_case(sign):
            signs.append(" ")
        signs.append(sign)
    return "".join(signs) + (" " if text and _has_no_case(text[-1]) else "")
