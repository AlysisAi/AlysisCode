"""Where the programs are that Alysis starts itself.

Windows looks for a program named without a folder in the current folder before it
looks in PATH. Someone who starts ``alysis`` in a project has that project as the
current folder, so a ``git.exe`` lying in it would be the one that starts.
"""

from __future__ import annotations

import os
from pathlib import Path

_IS_WINDOWS = os.name == "nt"


def host_program(name: str) -> str:
    """What to start for ``name``: on Windows its full path, from Windows itself or PATH.

    A program that is in neither place gives a path that doesn't exist, so starting it
    fails as it does for any missing program instead of falling back to the current folder.
    """
    if not _IS_WINDOWS:
        return name
    system = Path(os.environ.get("SystemRoot") or r"C:\Windows", "System32")
    file = name if name.lower().endswith(".exe") else f"{name}.exe"
    folders = (Path(part.strip('"')) for part in os.environ.get("PATH", "").split(os.pathsep))
    for folder in (system, *(folder for folder in folders if folder.is_absolute())):
        try:
            if (folder / file).is_file():
                return os.fspath(folder / file)
        except (OSError, ValueError):
            continue
    return os.fspath(system / file)
