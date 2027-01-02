"""File globs as ripgrep's ``--glob`` reads them, for the searches that run without it.

The rules are .gitignore's: a pattern without a slash matches a name at any depth, one with a
slash is anchored to the searched folder, ``*`` and ``?`` stay inside one folder, ``**`` spans
folders (``src/**/*.py`` includes ``src/app.py``), ``{ts,tsx}`` gives alternatives and a leading
``!`` leaves files or whole folders out. The last pattern that matches decides.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Callable
from functools import lru_cache, partial
from itertools import groupby
from pathlib import Path

from ..git_safe import git_spelling

_MAX_ALTERNATIVES = 64
_ALTERNATIVES = re.compile(r"\{([^{}]*,[^{}]*)\}")
# What signs of a pattern become. Every other piece stands for one character.
_STAR = "[^/]*"
_FOLDERS = "(?:[^/]+/)*"
_REST = ".*"
_OPEN, _OR, _CLOSE = "(?:", "|", ")"
_SIGNS = frozenset({_STAR, _FOLDERS, _REST, _OPEN, _OR, _CLOSE})


def glob_spellings(pattern: str) -> list[str]:
    """What a pattern can mean, so that a file it names is found.

    ``app/[id]/page.tsx`` is the path of a file in many web projects, but as a pattern its
    brackets stand for one letter; braces around a name are the same. And an accented letter can
    be saved as one character or as a letter and an accent (names from a Mac), which look alike.
    """
    if "\\" in pattern or _ALTERNATIVES.search(pattern) or re.search(r"\[[^\]]*[{}]", pattern):
        meanings = [pattern]  # Whoever wrote this spelled out which of them are signs.
    else:
        meanings = [re.sub(r"[\[{}]", lambda found: f"[{found.group()}]", pattern)]
        if "[" not in pattern or "]" in pattern[pattern.rindex("[") + 2 :]:
            meanings.insert(0, pattern.replace("{", "").replace("}", ""))
    return list(
        dict.fromkeys(
            unicodedata.normalize(form, meaning) if form else meaning
            for meaning in meanings
            for form in (None, "NFC", "NFD")
        )
    )


def without_alternatives(pattern: str) -> list[str]:
    """``*.{ts,tsx}`` as ``*.ts`` and ``*.tsx``, for what doesn't know braces."""
    patterns = [pattern]
    while found := next((m for p in patterns if (m := _ALTERNATIVES.search(p))), None):
        whole = found.string
        at = patterns.index(whole)
        patterns[at : at + 1] = [
            whole[: found.start()] + choice + whole[found.end() :]
            for choice in found.group(1).split(",")
        ]
        if len(patterns) > _MAX_ALTERNATIVES:
            return [pattern]
    return list(dict.fromkeys(filter(None, patterns))) or [pattern]


def clean_globs(globs: list[str] | None, *, base: str = "") -> list[str]:
    """The usable patterns of a tool call, relative to the searched folder.

    ``base`` is that folder's own path from the workspace ("" for the workspace itself). A
    pattern written from the workspace works too: ``src/lib/*.py`` when searching ``src``.
    """
    cleaned: list[str] = []
    prefix = f"{base.strip('/')}/" if base.strip("./") else ""
    for raw in globs or []:
        pattern = str(raw).strip()
        negation, body = ("!", pattern[1:]) if pattern.startswith("!") else ("", pattern)
        if os.sep == "\\":
            body = body.replace("\\", "/")
        while body.startswith("./"):
            body = body[2:]
        if not body:
            continue
        bodies = [body]
        if prefix and body.startswith(prefix) and body != prefix:
            bodies.append(body[len(prefix) :])
        cleaned += [
            negation + spelling
            for body in bodies
            for one in without_alternatives(body)
            for spelling in glob_spellings(one)
        ]
    return cleaned


def _pieces(pattern: str) -> list[str]:
    """The pattern sign by sign, each as a regular expression."""
    out: list[str] = []
    index = 0
    depth = 0
    last_bracket, last_brace = pattern.rfind("]"), pattern.rfind("}")
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**", index) and (index == 0 or pattern[index - 1] == "/"):
            if pattern.startswith("**/", index):
                out.append(_FOLDERS)
                index += 3
                continue
            if index + 2 == len(pattern):
                out.append(_REST)
                index += 2
                continue
        if char == "*":
            out.append(_STAR)
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            start = index + 2 if pattern[index + 1 : index + 2] in ("!", "^") else index + 1
            end = pattern.find("]", start + 1) if start < last_bracket else -1
            if end < 0:
                out.append(re.escape(char))
            else:
                members = re.sub(r"([\\\[\]^&~|])", r"\\\1", pattern[start:end])
                out.append(f"(?!/)[{'^' if start == index + 2 else ''}{members}]")
                index = end
        elif char == "{" and index < last_brace:
            depth += 1
            out.append(_OPEN)
        elif char == "}" and depth:
            depth -= 1
            out.append(_CLOSE)
        elif char == "," and depth:
            out.append(_OR)
        elif char == "\\" and index + 1 < len(pattern):
            index += 1
            out.append(re.escape(pattern[index]))
        else:
            out.append(re.escape(char))
        index += 1
    return out + [_CLOSE] * depth


def _expression(pieces: list[str]) -> str:
    """One regular expression for a pattern without alternatives.

    What stands between two stars has a fixed length, so where it fits first is as good as any
    place further on. A star therefore keeps its choice, "(?>...)": otherwise a name that doesn't
    match "*a*a*a*a*b" is divided among the stars in every possible way, which has no end. The
    same goes for "**/" and whole folders.
    """

    def _in_steps(repeat: str, parts: list[str]) -> str:
        first, *others = parts
        if not others:
            return first
        steps = "".join(f"(?>{repeat}?{part})" for part in others[:-1])
        return f"{first}{steps}{repeat}{others[-1]}"

    folders = "".join(pieces).split(_FOLDERS)
    return _in_steps(_FOLDERS, [_in_steps(_STAR, part.split(_STAR)) for part in folders])


def _reaches_end(pieces: list[str | re.Pattern[str]], path: str) -> bool:
    """Whether a pattern with alternatives takes all of ``path``.

    They differ in length, so no choice is the best one. Followed are the places in ``path`` that
    the pattern can have come to; ways that meet at one are followed once.
    """
    places = {0}
    outer: list[tuple[set[int], set[int]]] = []  # where an alternative starts, and may have ended
    for piece in pieces:
        if piece == _OPEN:
            outer.append((places, set()))
        elif piece == _OR:
            outer[-1][1].update(places)
            places = outer[-1][0]
        elif piece == _CLOSE:
            places = places | outer.pop()[1]
        elif isinstance(piece, re.Pattern):
            places = {found.end() for at in places if (found := piece.match(path, at))}
        elif places and piece == _FOLDERS:
            first = min(places)
            places = places | {at for at in range(first + 1, len(path) + 1) if path[at - 1] == "/"}
        elif places:
            reached: set[int] = set()
            until = -1
            for at in sorted(places):
                if at > until:
                    until = path.find("/", at) if piece == _STAR else -1
                    until = len(path) if until < 0 else until
                    reached.update(range(at, until + 1))
            places = reached
    return len(path) in places


def _compile(pattern: str) -> tuple[Callable[[str], object], bool] | None:
    """What tells whether a whole relative path fits, and whether only folders are meant."""
    body = pattern.rstrip("/")
    folders_only = body != pattern
    if not body:
        return None
    pieces = _pieces(body.lstrip("/"))
    try:
        if _OPEN not in pieces:
            anchor = "" if "/" in body else "(?:.*/)?"
            return re.compile(anchor + _expression(pieces), re.DOTALL).fullmatch, folders_only
        if "/" not in body:
            pieces.insert(0, _FOLDERS)
        joined: list[str | re.Pattern[str]] = []
        for sign, group in groupby(pieces, _SIGNS.__contains__):
            if sign:
                joined.extend(group)
            else:
                joined.append(re.compile("".join(group), re.DOTALL))
        return partial(_reaches_end, joined), folders_only
    except re.error:
        return None


# Kept by the list, for all of its patterns are asked about every file: kept one by one, a list with
# more than there is room for would be compiled anew for each. An ignore file in every folder of a
# deep path has room.
@lru_cache(maxsize=32)
def _compiled(patterns: tuple[str, ...]) -> list[tuple[str, Callable[[str], object], bool]]:
    """The patterns that can match, the last one first."""
    return [
        (pattern, *compiled)
        for pattern in reversed(patterns)
        if (compiled := _compile(pattern.removeprefix("!")))
    ]


def last_match(patterns: list[str], rel_path: str, *, is_dir: bool = False) -> str | None:
    """The pattern that decides about a path: the last one that matches, with its "!"."""
    for pattern, fits, folders_only in _compiled(tuple(patterns)):
        if (is_dir or not folders_only) and fits(rel_path):
            return pattern
    return None


def matches_globs(rel_path: str, globs: list[str] | None) -> bool:
    """Whether a file is in the scope the patterns give."""
    if not globs:
        return True
    parts = rel_path.split("/")
    for depth in range(1, len(parts)):
        if (last_match(globs, "/".join(parts[:depth]), is_dir=True) or "").startswith("!"):
            return False
    if decides := last_match(globs, rel_path):
        return not decides.startswith("!")
    return all(pattern.startswith("!") for pattern in globs)


def ignore_patterns(
    folder: Path, names: tuple[str, ...] = (".gitignore", ".ignore", ".rgignore")
) -> list[str]:
    """The rules of the ignore files in ``folder``, in their order. By default those of ripgrep.

    As in Git, one that is a link isn't read: it can lead to any file. The lines are Git's too: one
    ends at a line feed and at most one carriage return before it, and only spaces behind a rule
    don't count, unless a backslash keeps them. "Icon\\r\\r" names a file with a return in its name.
    """
    patterns: list[str] = []
    for name in names:
        if (folder / name).is_symlink():
            continue
        try:
            text = (folder / name).read_bytes().decode("utf-8-sig", errors="replace")
        except OSError:
            continue
        for line in text.split("\n"):
            line = line.removesuffix("\r")
            pattern = line.rstrip(" ")
            backslashes = len(pattern) - len(pattern.rstrip("\\"))
            if backslashes % 2:
                pattern = line[: len(pattern) + 1]
            if pattern and not pattern.startswith("#"):
                patterns.append(pattern)
    return patterns


def is_ignored(rel_path: str, rules: list[tuple[str, list[str]]], *, is_dir: bool = False) -> bool:
    """Whether ignore files leave a path out: the innermost folder's last match decides."""
    rel_path = git_spelling(rel_path)
    for folder, patterns in reversed(rules):
        inner = rel_path[len(git_spelling(folder)) :]
        if decides := last_match(patterns, inner, is_dir=is_dir):
            return not decides.startswith("!")
    return False
