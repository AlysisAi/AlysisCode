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
from functools import lru_cache

_MAX_ALTERNATIVES = 64
_ALTERNATIVES = re.compile(r"\{([^{}]*,[^{}]*)\}")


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


def _translate(pattern: str) -> str:
    out: list[str] = []
    index = 0
    depth = 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**", index) and (index == 0 or pattern[index - 1] == "/"):
            if pattern.startswith("**/", index):
                out.append("(?:[^/]+/)*")
                index += 3
                continue
            if index + 2 == len(pattern):
                out.append(".*")
                index += 2
                continue
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            start = index + 2 if pattern[index + 1 : index + 2] in ("!", "^") else index + 1
            end = pattern.find("]", start + 1)
            if end < 0:
                out.append(re.escape(char))
            else:
                members = re.sub(r"([\\\[\]^&~|])", r"\\\1", pattern[start:end])
                out.append(f"(?!/)[{'^' if start == index + 2 else ''}{members}]")
                index = end
        elif char == "{" and "}" in pattern[index:]:
            depth += 1
            out.append("(?:")
        elif char == "}" and depth:
            depth -= 1
            out.append(")")
        elif char == "," and depth:
            out.append("|")
        elif char == "\\" and index + 1 < len(pattern):
            index += 1
            out.append(re.escape(pattern[index]))
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out) + ")" * depth


@lru_cache(maxsize=512)
def _compiled(pattern: str) -> tuple[re.Pattern[str], bool] | None:
    """The pattern over a whole relative path, and whether it only names folders."""
    body = pattern.rstrip("/")
    folders_only = body != pattern
    if not body:
        return None
    anchored = "/" in body
    try:
        expression = _translate(body.lstrip("/"))
        return (
            re.compile(expression if anchored else f"(?:.*/)?(?:{expression})", re.DOTALL),
            folders_only,
        )
    except re.error:
        return None


def glob_matches(pattern: str, rel_path: str, *, is_dir: bool = False) -> bool:
    compiled = _compiled(pattern)
    if compiled is None or (compiled[1] and not is_dir):
        return False
    return compiled[0].fullmatch(rel_path) is not None


def matches_globs(rel_path: str, globs: list[str] | None) -> bool:
    """Whether a file is in the scope the patterns give."""
    if not globs:
        return True
    parts = rel_path.split("/")
    for depth in range(1, len(parts)):
        folder = "/".join(parts[:depth])
        for pattern in reversed(globs):
            if glob_matches(pattern.removeprefix("!"), folder, is_dir=True):
                if pattern.startswith("!"):
                    return False
                break
    for pattern in reversed(globs):
        if glob_matches(pattern.removeprefix("!"), rel_path):
            return not pattern.startswith("!")
    return all(pattern.startswith("!") for pattern in globs)
