"""Pick the executable a stdio MCP server launch runs, before the process starts.

The transport launches the path chosen here, so implicit Windows .exe or PATH lookup at
process creation cannot start a different file from the one that was found.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from pathlib import Path


def resolve_launch(
    command: str, *, env: Mapping[str, str], cwd: Path, windows: bool, windows_pathext: bool = True
) -> str | None:
    """Select an invocation path without substituting its canonical target.

    Native Windows first launch only appends .exe; child-PATH/PATHEXT fallback
    remains the existing transport resolver. Shell inspection uses PATHEXT.
    """
    environment = {key.upper(): value for key, value in env.items()} if windows else env
    path_value = environment.get("PATH", os.defpath)
    if not windows:
        if "/" in command:
            candidate = Path(command)
            candidate = candidate if candidate.is_absolute() else cwd / candidate
            try:
                return os.fspath(candidate) if candidate.is_file() else None
            except (OSError, ValueError):
                return None
        # Relative PATH entries are relative to the child's actual working dir.
        search = os.pathsep.join(
            os.fspath(Path(part) if Path(part).is_absolute() else cwd / part)
            for part in path_value.split(os.pathsep)
        )
        found = shutil.which(command, path=search)
        return found
    extensions = (
        [
            part.strip()
            for part in environment.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
            if part.strip()
        ]
        if windows_pathext
        else [".exe"]
    )
    suffix = Path(command).suffix.casefold()
    names = [command] if suffix or command.endswith(".") else [command + ext for ext in extensions]
    # Include case variants for deterministic non-Windows authoring fixtures;
    # the Windows filesystem performs the same case-insensitive lookup itself.
    if not suffix:
        names += [command + ext.lower() for ext in extensions]
    has_directory = "/" in command or "\\" in command
    roots = (
        [cwd]
        if has_directory
        else [cwd, *(Path(part.strip('"')) for part in path_value.split(os.pathsep) if part)]
    )
    if not windows_pathext and os.name == "nt":
        # CreateProcess uses the parent's application/current/system directories
        # and PATH, not the child's cwd or its overridden PATH/PATHEXT.
        cwd = Path.cwd()
        if has_directory:
            roots = [cwd]
        else:
            import ctypes

            application = ctypes.create_unicode_buffer(32768)
            system = ctypes.create_unicode_buffer(32768)
            windows_dir = ctypes.create_unicode_buffer(32768)
            if not ctypes.windll.kernel32.GetModuleFileNameW(None, application, len(application)):
                raise OSError("Cannot inspect the Windows executable search path.")
            if not ctypes.windll.kernel32.GetSystemDirectoryW(system, len(system)):
                raise OSError("Cannot inspect the Windows executable search path.")
            if not ctypes.windll.kernel32.GetWindowsDirectoryW(windows_dir, len(windows_dir)):
                raise OSError("Cannot inspect the Windows executable search path.")
            roots = [
                Path(application.value).parent,
                cwd,
                Path(system.value),
                Path(windows_dir.value) / "System",
                Path(windows_dir.value),
                *(Path(part.strip('"')) for part in path_value.split(os.pathsep) if part),
            ]
    for root in roots:
        root = root if root.is_absolute() else cwd / root
        for name in names:
            candidate = root / name
            try:
                if candidate.is_file():
                    return os.path.abspath(candidate)
            except (OSError, ValueError):
                continue
    return None
