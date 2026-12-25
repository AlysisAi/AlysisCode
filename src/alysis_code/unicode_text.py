"""Unicode scalar text at boundaries receiving UTF-16 strings from UI hosts."""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path
from typing import Any

_SURROGATE = re.compile(r"[\ud800-\udfff]")


def well_formed_text(value: str) -> str:
    """Replace isolated UTF-16 surrogates without altering valid Unicode text."""
    if value.isascii() or _SURROGATE.search(value) is None:
        return value
    return value.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le", errors="replace")


def existing_path_spelling(root: Path, path: Path) -> Path:
    """The entry under ``root`` that ``path`` names, when only its Unicode form differs.

    "έ" can be one character or a letter and an accent. Files from a Mac often use the second
    form and models write the first; Linux and Windows treat them as two names. A name that
    exists as written, or that matches several entries, is left alone.
    """
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return path
    found = root
    for index, part in enumerate(parts):
        exact = found / part
        if not os.path.lexists(exact):
            wanted = unicodedata.normalize("NFC", part)
            if part.isascii():
                return found.joinpath(*parts[index:])
            try:
                names = [
                    name
                    for name in os.listdir(found)
                    if unicodedata.normalize("NFC", name) == wanted
                ]
            except OSError:
                names = []
            if len(names) != 1:
                return found.joinpath(*parts[index:])
            exact = found / names[0]
        found = exact
    return found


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
