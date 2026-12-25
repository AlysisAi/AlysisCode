"""PowerShell filters that pick files by their name, for telling beforehand which files they pick.

``Where-Object { $_.Name.StartsWith('old') -and $_.Extension -eq '.txt' }`` depends on nothing but
the names, so its result can be known without running it. Only plain tests of ``Name``,
``BaseName`` and ``Extension`` against fixed text are read, and whether something is a folder.
Everything else is not a name filter here, and the caller says that it doesn't know.

.NET compares text by rules that depend on the kind of comparison and partly on the computer's
language. Where those rules could give another answer than this module, ``picks`` says ``None``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_TEXT = r"'(?:[^'\r\n]|'')*'|\"[^\"$`\r\n]*\"|\$(?!_\b)\w+"
_ITEM = r"\$(?:_|PSItem)"
_PROPERTY = r"(?P<property>Name|BaseName|Extension)"
_COMPARISON = re.compile(
    rf"{_ITEM}\.{_PROPERTY}\s+-(?P<operator>i?(?:not)?(?:eq|ne|like|match|in))\s+"
    rf"(?P<operand>@\(\s*(?:{_TEXT})(?:\s*,\s*(?:{_TEXT}))*\s*\)|(?:{_TEXT})(?:\s*,\s*(?:{_TEXT}))*)",
    re.IGNORECASE,
)
_CALL = re.compile(
    rf"(?P<not>(?:-not\s*|!\s*)?){_ITEM}\.{_PROPERTY}\.(?P<operator>StartsWith|EndsWith|Contains)"
    rf"\(\s*(?P<operand>{_TEXT})\s*"
    r"(?:,\s*(?:\[(?:System\.)?StringComparison\]::|['\"])(?P<kind>Ordinal(?:IgnoreCase)?)['\"]?\s*)?\)",
    re.IGNORECASE,
)
_IS_FOLDER = re.compile(rf"(?P<not>(?:-not\s*|!\s*)?){_ITEM}\.PSIsContainer\b", re.IGNORECASE)
_JOIN = re.compile(r"\s+-(and|or)\s+", re.IGNORECASE)
_BLOCK = re.compile(
    r"(?<=\|)(?P<command>\s*(?:Where-Object|where|\?)\s*)(?:-FilterScript\s*)?\{\s*", re.IGNORECASE
)
_ANY, _MANY = object(), object()


@dataclass(frozen=True)
class NameTest:
    kind: str  # "folder", "equals", "starts", "ends", "contains" or "pattern"
    property: str = "name"
    texts: tuple[str, ...] = ()
    #: For "pattern": one list of characters, ``_ANY`` and ``_MANY`` for each alternative.
    patterns: tuple[tuple[object, ...], ...] = ()
    ignore_case: bool = True
    by_language: bool = False
    negated: bool = False

    def picks(self, name: str, *, folder: bool) -> bool | None:
        answer = folder if self.kind == "folder" else self._compare(_part(self, name, folder))
        return None if answer is None else answer != self.negated

    def _compare(self, name: str) -> bool | None:
        if self.kind == "pattern":
            return _agreed(
                any(_fits(name, item, broad) for item in self.patterns) for broad in (False, True)
            )
        if self.kind == "equals":
            narrow, broad = (
                any(
                    len(name) == len(text)
                    and all(_same(a, b, wide) for a, b in zip(name, text, strict=True))
                    for text in self.texts
                )
                for wide in (False, True)
            )
            if narrow == broad and (narrow or _loose(name) not in map(_loose, self.texts)):
                return narrow
            return None if narrow != broad or not _plain(name, *self.texts) else narrow
        text = self.texts[0]
        if self.by_language:
            return _by_language(name, text, ends=self.kind == "ends")
        if not self.ignore_case:
            return _found(name, text, self.kind, lambda a, b: a == b)
        return _agreed(
            _found(name, text, self.kind, lambda a, b, wide=wide: _same(a, b, wide))
            for wide in (False, True)
        )


@dataclass(frozen=True)
class NameFilter:
    tests: tuple[NameTest, ...]
    any_of: bool = False

    def picks(self, name: str, *, folder: bool) -> bool | None:
        """Whether the filter lets it through; ``None`` when that can't be told for certain."""

        answers = [test.picks(name, folder=folder) for test in self.tests]
        if self.any_of in answers:  # one True decides an "or", one False an "and"
            return self.any_of
        return None if None in answers else not self.any_of


def take_name_filters(command: str, marker: str, filters: list[NameFilter | str]) -> str:
    """``command`` with each filter's block replaced by ``marker`` and its number in ``filters``.

    A block that is more than a name filter is kept there as its text.
    """

    if marker in command:
        return command
    result, at = "", 0
    for block in _BLOCK.finditer(command):
        if block.start() < at:
            continue
        read = _conditions(command, block.end()) or _block(command, block.end())
        if read is None:
            continue
        found, end = read
        result += f"{command[at : block.start()]}{block['command']} {marker}{len(filters)} "
        filters.append(found)
        at = end
    return result + command[at:]


def simple_filter(words: list[str]) -> NameFilter | None:
    """``Where-Object Name -like 'old*'``, from its words."""

    if len(words) != 3 or any(char in words[2] for char in "$`,\"'"):
        return None
    quoted = f"$_.{words[0]} {words[1]} '{words[2]}'"
    match = _COMPARISON.fullmatch(quoted)
    test = _comparison(match, "") if match else None
    return NameFilter((test,)) if test else None


def _conditions(command: str, at: int) -> tuple[NameFilter, int] | None:
    tests: list[NameTest] = []
    joins: set[str] = set()
    while True:
        bracket = re.compile(r"\(\s*").match(command, at)
        at = bracket.end() if bracket else at
        test = None
        for kind, read in ((_CALL, _call), (_COMPARISON, _comparison), (_IS_FOLDER, _is_folder)):
            match = kind.match(command, at)
            if match:
                test = read(match, command)
                at = match.end()
                break
        if test is None:
            return None
        tests.append(test)
        if bracket:
            closing = re.compile(r"\s*\)").match(command, at)
            if closing is None:
                return None
            at = closing.end()
        end = re.compile(r"\s*\}").match(command, at)
        if end:
            # PowerShell gives -and and -or the same rank, so a mix depends on their order.
            return (NameFilter(tuple(tests), "or" in joins), end.end()) if len(joins) < 2 else None
        join = _JOIN.match(command, at)
        if join is None:
            return None
        joins.add(join.group(1).lower())
        at = join.end()


def _block(command: str, at: int) -> tuple[str, int] | None:
    """The text up to the brace that closes a block; ``None`` when that isn't plain to see."""

    depth = 1
    for piece in re.finditer(
        r"'(?:[^']|'')*'|\"(?:[^\"`]|`.|\"\")*\"|`.|['\"#{}]", command[at:], re.DOTALL
    ):
        if piece.group() in {"'", '"', "#"}:
            return None
        depth += {"{": 1, "}": -1}.get(piece.group(), 0)
        if not depth:
            return command[at : at + piece.start()], at + piece.end()
    return None


def _call(match: re.Match[str], command: str) -> NameTest | None:
    text = _fixed_text(match["operand"], command)
    if not text:
        return None
    operator, kind = match["operator"].lower(), (match["kind"] or "").lower()
    if operator == "contains" and kind:
        return None  # Windows PowerShell has no such call.
    return NameTest(
        {"startswith": "starts", "endswith": "ends"}.get(operator, operator),
        match["property"].lower(),
        (text,),
        ignore_case=kind == "ordinalignorecase",
        by_language=not kind and operator != "contains",
        negated=bool(match["not"]),
    )


def _is_folder(match: re.Match[str], _command: str) -> NameTest:
    return NameTest("folder", negated=bool(match["not"]))


def _comparison(match: re.Match[str], command: str) -> NameTest | None:
    texts = [_fixed_text(item, command) for item in re.findall(_TEXT, match["operand"])]
    operator = match["operator"].lower().removeprefix("i") or "in"
    if match["operator"].lower() == "in":
        operator = "in"
    negated = operator.startswith("n")
    kind = operator.removeprefix("not") if operator != "ne" else "eq"
    if kind in {"noteq", "notne"} or operator in {"noteq", "notne"}:
        return None  # no such operators
    if None in texts or (kind != "in" and (len(texts) != 1 or match["operand"].startswith("@"))):
        return None
    known = tuple(text for text in texts if text is not None)
    name = match["property"].lower()
    if kind in {"eq", "in"}:
        return NameTest("equals", name, known, negated=negated)
    patterns = _wildcards(known[0]) if kind == "like" else _expression(known[0])
    if patterns is None:
        return None
    return NameTest("pattern", name, patterns=patterns, negated=negated)


def _fixed_text(word: str, command: str) -> str | None:
    """The text of a quoted word, or of a variable that is set once and to such a word."""

    if not word.startswith("$"):
        inner = word[1:-1]
        return inner.replace("''", "'") if word[0] == "'" else inner
    name = re.escape(word[1:])
    # Set in another way as well, or by a command: what it holds then isn't plain to see.
    uses = re.findall(rf"\${name}\s*(?:[-+*/%]?=|\+\+|--)|\${name}\s+in\b", command, re.IGNORECASE)
    by_name = re.search(r"\b(?:Set-Variable|New-Variable|sv|nv|param)\b", command, re.IGNORECASE)
    value = re.search(
        rf"(?:^|[;\n{{])\s*\${name}\s*=\s*('(?:[^'\r\n]|'')*'|\"[^\"$`\r\n]*\")\s*(?:[;\r\n]|$)",
        command,
        re.IGNORECASE,
    )
    if len(uses) != 1 or by_name or value is None:
        return None
    return _fixed_text(value.group(1), "")


def _wildcards(text: str) -> tuple[tuple[object, ...], ...] | None:
    if any(char in text for char in "[]`"):
        return None
    return (tuple({"*": _MANY, "?": _ANY}.get(char, char) for char in text),)


def _expression(text: str) -> tuple[tuple[object, ...], ...] | None:
    """A regular expression of plain characters, ``.``, ``.*``, ``^``, ``$`` and ``|``."""

    found = []
    for part in re.split(r"(?<!\\)\|", text):
        start, part = part.startswith("^"), part.removeprefix("^")
        end = part.endswith("$") and not part.endswith("\\$")
        part = part[:-1] if end else part
        pattern: list[object] = [] if start else [_MANY]
        for piece in re.findall(r"\.\*|\\.|.", part, re.DOTALL):
            if piece == ".*":
                pattern.append(_MANY)
            elif piece == ".":
                pattern.append(_ANY)
            elif len(piece) == 2 and not piece[1].isalnum():
                pattern.append(piece[1])
            elif len(piece) == 1 and piece not in "\\*+?()[]{}^$|":
                pattern.append(piece)
            else:
                return None
        found.append(tuple(pattern if end else [*pattern, _MANY]))
    return tuple(found)


def _part(test: NameTest, name: str, folder: bool) -> str:
    stem, dot, ending = name.rpartition(".")
    if test.property == "extension":
        return dot + ending if dot and ending else ""
    if test.property == "basename" and dot and not folder:
        return stem
    return name


def _agreed(answers) -> bool | None:
    narrow, broad = answers
    return narrow if narrow == broad else None


def _same(first: str, second: str, wide: bool) -> bool:
    """The same letter but for its case; ``wide`` also takes pairs that systems disagree about."""

    if first == second:
        return True
    if first.casefold() != second.casefold() and first.upper() != second.upper():
        return False
    simple = all(char.upper().lower() == char.lower() == char.casefold() for char in first + second)
    return wide or (simple and first.lower() == second.lower())


def _found(name: str, text: str, kind: str, same) -> bool:
    size = len(text)
    places = {"starts": [0], "ends": [len(name) - size]}.get(kind, range(len(name) - size + 1))
    return any(
        at >= 0
        and at + size <= len(name)
        and all(same(a, b) for a, b in zip(name[at : at + size], text, strict=True))
        for at in places
    )


def _fits(name: str, pattern: tuple[object, ...], wide: bool) -> bool:
    reached = {0}
    for piece in pattern:
        if piece is _MANY:
            reached = set(range(min(reached), len(name) + 1))
        else:
            reached = {
                at + 1
                for at in reached
                if at < len(name) and (piece is _ANY or _same(name[at], str(piece), wide))
            }
        if not reached:
            return False
    return len(name) in reached


def _loose(text: str) -> str:
    """``text`` without anything that a comparison by language may pass over."""

    apart = unicodedata.normalize("NFKD", text).casefold()
    return "".join(char for char in apart if unicodedata.category(char)[0] not in "MC")


def _plain(*texts: str) -> bool:
    return all(
        unicodedata.normalize("NFKC", char) == char
        and len(char.casefold()) == 1
        and unicodedata.category(char)[0] not in "MC"
        for text in texts
        for char in text
    )


def _by_language(name: str, text: str, *, ends: bool) -> bool | None:
    if name.endswith(text) if ends else name.startswith(text):
        rest = name[: len(name) - len(text)] if ends else name[len(text) :]
        if not rest or not _plain(name, text):
            return True if not rest else None
        pair = (rest[-1], text[0]) if ends else (text[-1], rest[0])
        # Some languages sort two Latin letters as one ("ch", "sz"), so half of it is no match.
        return None if all(char.isalpha() and char < "\u0250" for char in pair) else True
    whole, part = _loose(name), _loose(text)
    if whole.endswith(part) if ends else whole.startswith(part):
        return False if _plain(name, text) else None
    return False
