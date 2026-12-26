"""Walk a folder without entering the links and Windows junctions inside it.

``os.walk`` leaves out symbolic links but follows junctions, which Windows itself puts into
ordinary folders (``Documents`` holds three). What lies behind either is another place, which
nobody chose by naming the folder.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

_SHOWN = 20
_IGNORE_FILES = frozenset({".gitignore", ".ignore", ".rgignore"})


@dataclass
class LeftOut:
    """What a listing or search below a folder leaves out, named from that folder."""

    links: list[str] = field(default_factory=list)
    # Files with a second name (hard links): that name can lie in a folder nobody chose.
    second_names: list[str] = field(default_factory=list)
    # Folders with keys and sign-ins, below a folder outside the project.
    key_folders: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.links or self.second_names)


def has_second_name(path: str | Path) -> bool:
    """Whether a file is hard-linked. DirEntry can't tell on Windows; a path's stat can."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink > 1


def shapes_a_search(path: Path) -> bool:
    """Whether a search takes its rules from this file: ignore files and Git's own settings."""
    return path.name.casefold() in _IGNORE_FILES or (
        ".git" in path.parts and "objects" not in path.parts
    )


def is_link(path: str | Path) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def link_above(root: Path, rel_path: str, known: dict[str, str | None]) -> str | None:
    """The folder between ``root`` and ``rel_path`` that is a link. ``known`` keeps those looked at."""
    folder = rel_path.rpartition("/")[0]
    if not folder:
        return None
    if folder not in known:
        known[folder] = link_above(root, folder, known) or (
            folder if is_link(root / folder) else None
        )
    return known[folder]


def walk_without_links(
    top: str | Path,
    *,
    onerror: Callable[[OSError], None] | None = None,
    on_link: Callable[[Path], None] | None = None,
) -> Iterator[tuple[str, list[str], list[str]]]:
    """``os.walk`` from the top down; ``on_link`` hears of every folder link left out."""
    for current, folders, files in os.walk(top, onerror=onerror):
        if current != os.fspath(top) and is_link(current):
            # It was an ordinary folder when its parent was read.
            folders.clear()
            if on_link is not None:
                on_link(Path(current))
            continue
        ordinary = []
        for name in folders:
            path = Path(current) / name
            if not is_link(path):
                ordinary.append(name)
            elif on_link is not None:
                on_link(path)
        folders[:] = ordinary
        yield current, folders, files


def left_out_notes(left: LeftOut, *, contents: bool) -> dict[str, object]:
    """What a result says about them. A listing (not ``contents``) shows the files' names."""

    def shown(names: list[str]) -> list[str]:
        return sorted(names, key=lambda name: (name.count("/"), name))[:_SHOWN]

    notes: dict[str, object] = {}
    if left.links:
        notes["linked_folders_left_out"] = {
            "folders": shown(left.links),
            "count": len(left.links),
            "note": "These folders are links to other places. What is in them was not looked at.",
        }
    if left.key_folders:
        notes["key_folders_left_out"] = {
            "folders": shown(left.key_folders),
            "count": len(left.key_folders),
            "note": "These folders hold keys or sign-ins. What is in them was not looked at.",
        }
    if contents and left.second_names:
        notes["files_not_searched"] = {
            "files": shown(left.second_names),
            "count": len(left.second_names),
            "note": "These files also exist under another name (hard links) and were not searched.",
        }
    return notes
