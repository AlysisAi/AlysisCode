"""Unicode scalar text at boundaries receiving UTF-16 strings from UI hosts."""

from __future__ import annotations

import itertools
import os
import re
import unicodedata
from collections.abc import Collection
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

_SURROGATE = re.compile(r"[\ud800-\udfff]")

#: Characters a person can't tell apart, or hardly, under the plain one that models write for
#: them: the spaces French puts before ":" and "€", curly quotes, and the different dashes.
ALIKE_CHARACTERS = {
    " ": "\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u202f\u205f\u3000",
    "'": "\u2018\u2019\u201a\u201b\u2032\u02bc",
    '"': "\u201c\u201d\u201e\u201f\u2033",
    "-": "\u2010\u2011\u2012\u2013\u2014\u2015\u2212",
}
_PLAIN_CHARACTERS = {ord(one): plain for plain, alike in ALIKE_CHARACTERS.items() for one in alike}


def plain_characters(value: str) -> str:
    """``value`` with plain spaces, quotes and dashes, every character at the place it had."""
    return value.translate(_PLAIN_CHARACTERS)


class _WithoutMarks(dict[int, str | int | None]):
    """A table for str.translate, filled as characters turn up."""

    def __missing__(self, code: int) -> str | int | None:
        char = chr(code)
        kept: str | int | None = None if unicodedata.combining(char) else code
        name = unicodedata.name(char, "")
        if name.startswith(("LATIN ", "CYRILLIC ")):
            # The stroke of \u0142 or the missing dot of \u0131 is no mark of its own in Unicode,
            # only part of the letter's name.
            plain = name.partition(" WITH ")[0].replace(" DOTLESS ", " ")
            if plain != name:
                try:
                    kept = unicodedata.lookup(plain)
                except KeyError:  # No such letter without it.
                    pass
        self[code] = kept
        return kept


#: For ``str.translate`` on decomposed text: drops accents and other marks, and gives a letter
#: with a stroke, a hook or a missing dot the plain one that people type for it.
WITHOUT_MARKS = _WithoutMarks()


def name_meant(given: str, names: Collection[str]) -> str | None:
    """The one of ``names`` that is meant: as given, else in other letter case, else the only one
    that looks the same. Models put invisible characters into a name, or leave out its special
    ones. A name can hold them on purpose, as in Persian, so an exact one always comes first."""

    def seen(name: str) -> str:
        shown = "".join(char for char in name if unicodedata.category(char) != "Cf")
        return plain_characters(unicodedata.normalize("NFC", shown)).casefold()

    if given in names:
        return given
    for form in (str.casefold, seen):
        wanted = form(given)
        found = [name for name in names if form(name) == wanted]
        if len(found) == 1:
            return found[0]
    return None


def words_as_stored(given: str, stored: str, text: str) -> str:
    """``text`` with the characters of ``stored`` wherever it repeats ``given``.

    ``given`` is how a model wrote what the file holds as ``stored``, both of one length.
    """
    word = re.compile(r"\w+|\W")
    before, after = word.findall(given), word.findall(text)
    starts = [0, *itertools.accumulate(map(len, before))]
    for old, new, size in SequenceMatcher(None, before, after).get_matching_blocks():
        for offset in range(size):
            after[new + offset] = stored[starts[old + offset] : starts[old + offset + 1]]
    return "".join(after)


def well_formed_text(value: str) -> str:
    """Replace isolated UTF-16 surrogates without altering valid Unicode text."""
    if value.isascii() or _SURROGATE.search(value) is None:
        return value
    return value.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="replace")


def existing_path_spelling(root: Path, path: Path, *, alike: bool = False) -> Path:
    """The entry under ``root`` that ``path`` names, when only its Unicode form differs.

    "έ" can be one character or a letter and an accent. Files from a Mac often use the second
    form and models write the first; Linux and Windows treat them as two names. A name that
    exists as written, or that matches several entries, is left alone. With ``alike``, special
    spaces, quotes and dashes count as the plain ones: macOS puts a narrow no-break space into
    the name of every screenshot, before AM or PM.
    """

    def _form(name: str) -> str:
        name = unicodedata.normalize("NFC", name)
        return plain_characters(name) if alike else name

    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return path
    found = root
    for index, part in enumerate(parts):
        exact = found / part
        if not os.path.lexists(exact):
            wanted = _form(part)
            if part.isascii() and not (alike and any(char in part for char in ALIKE_CHARACTERS)):
                return found.joinpath(*parts[index:])
            try:
                names = [name for name in os.listdir(found) if _form(name) == wanted]
            except OSError:
                names = []
            if len(names) != 1:
                return found.joinpath(*parts[index:])
            exact = found / names[0]
        found = exact
    return found


def path_as_named(base: Path, raw: Any) -> str:
    """``raw`` without the spaces around it, except those that belong to a name.

    A name can start or end with a space, and the same name without it can be another file.
    ``base`` is the folder a relative path starts from.
    """
    given = "" if raw is None else str(raw)
    text = given.strip()
    if not text or text == given:
        return text
    before = given[: given.index(text)]
    after = given[len(before) + len(text) :]
    for named in dict.fromkeys((given, before + text, text + after)):
        if named != text and _in_its_folder(base / named):
            return named
    # A new file in a folder whose own name starts with a space.
    parts = Path(before + text).parts
    if before and len(parts) > 1 and _in_its_folder(base / parts[0]):
        return before + text
    return text


def _in_its_folder(path: Path) -> bool:
    # Windows leaves out spaces at the end when it looks for a name, so only the list tells.
    try:
        return path.name in os.listdir(path.parent)
    except (OSError, ValueError):
        return False


def well_formed_json(value: Any) -> Any:
    """The same JSON value with every text and key well formed, for a request sent as UTF-8.

    One cut emoji, in a tool's description for example, would otherwise stop the whole request."""
    if isinstance(value, str):
        return well_formed_text(value)
    if isinstance(value, dict):
        return {well_formed_json(key): well_formed_json(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [well_formed_json(child) for child in value]
    return value
