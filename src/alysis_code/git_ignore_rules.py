"""The files a person ignores in every project, for Git that runs without their settings.

Git in a sandbox doesn't see the home folder. Without these rules ``git add -A`` puts what
they keep out everywhere, such as ``.DS_Store`` or ``.idea``, into the project's history.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

_MOST_BYTES = 256 * 1024


def personal_ignore_rules(configured: str | None, *, writable: Iterable[Path]) -> bytes:
    """The text of the file ``core.excludesFile`` names, or of Git's usual one without it.

    None from a path that leads through a ``writable`` folder: a command could have put a link
    to any of the person's files there, and would get to read it.
    """
    if configured is None:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        path = Path(base) / "git" / "ignore"
    elif configured == "~" or configured.startswith("~/"):
        path = Path.home() / configured[2:]
    else:
        path = Path(configured)
    try:
        # Git takes a relative path from the folder it runs in, which is the project's.
        if not path.is_absolute() or not path.is_file():
            return b""
        if _leads_through(path, [folder for folder in writable if folder.exists()]):
            return b""
        with path.open("rb") as handle:
            rules = handle.read(_MOST_BYTES + 1)
    except (OSError, RuntimeError, ValueError):
        return b""
    if len(rules) > _MOST_BYTES or b"\0" in rules:
        return b""
    return rules if not rules or rules.endswith(b"\n") else rules + b"\n"


def _leads_through(path: Path, folders: list[Path]) -> bool:
    """Whether ``path`` or a link on the way to its file lies in one of ``folders``."""
    left = list(reversed(path.parts[1:]))
    place = Path(path.anchor)
    links = 0
    while left:
        part = left.pop()
        if part == "..":
            place = place.parent
            continue
        place = place / part
        # Asks for the folder, not its name: a Mac takes that in capitals and small letters.
        if any(os.path.samefile(place, folder) for folder in folders):
            return True
        if place.is_symlink():
            links += 1
            if links > 40:
                return True
            target = Path(os.readlink(place))
            left.extend(reversed(target.parts[1:] if target.is_absolute() else target.parts))
            place = Path(target.anchor) if target.is_absolute() else place.parent
    return False
