"""Recursive deletes aimed at the project itself, a folder above it, or the home folder.

A delete whose target *is* the workspace root, a folder that contains it, the home folder (or
a folder that contains it) or a filesystem root is flagged in every mode. A person confirms it,
except in Full access, where nothing asks and only the command denylist stops a delete.
``build``, ``node_modules`` or ``src/old`` are not critical; ``.``, ``..``, ``*`` in the
workspace root, ``~`` and ``$HOME`` are.

Detection reads the command as the delete card does (``command_deletes``): it follows folder
changes, variables, pipes and shell wrappers, and takes the recursive deletes (``rm -r``,
``rd /s``, ``del /s``, ``Remove-Item -Recurse``, ``find … -delete``). It is a seat belt
against accidents, not a sandbox: a determined script can delete the same files another way.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .command_deletes import folders_emptied
from .command_texts import CWD_SPELLINGS, HOME_SPELLINGS
from .shell_command_lexer import ShellDialect, host_dialect

_TRAILING_WILDCARD = re.compile(r"(?:^|[\\/])\*(?:\.\*)?$")


def critical_delete_targets(
    command: str,
    *,
    cwd: Path,
    workspace_root: Path,
    home: Path | None = None,
    dialect: ShellDialect | None = None,
) -> list[Path]:
    """Critical folders ``command`` would delete recursively, resolved; empty when none."""

    home_path = _resolved(home if home is not None else Path.home())
    workspace = _resolved(workspace_root)
    protected = _protected_folders(workspace, home_path)
    found: list[Path] = []
    emptied = folders_emptied(
        str(command or ""), cwd=cwd, home=home_path, dialect=dialect or host_dialect()
    )
    for folder, target in emptied:
        # Where the folder isn't certain, the one the command starts in is the best guess.
        resolved = _resolve_target(target, cwd=folder or cwd, home=home_path)
        if resolved is not None and _is_protected(resolved, protected) and resolved not in found:
            found.append(resolved)
    return found


def _is_protected(path: Path, protected: set[Path]) -> bool:
    if path in protected:
        return True
    # Another spelling of the same folder: letter case on a volume that ignores it.
    for folder in protected:
        try:
            if os.path.samefile(path, folder):
                return True
        except OSError:
            continue
    return False


def _resolved(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):  # RuntimeError: a loop of links, before Python 3.13
        return Path(os.path.abspath(path))


def _protected_folders(workspace: Path, home: Path) -> set[Path]:
    protected = {workspace, *workspace.parents, home, *home.parents}
    protected.add(Path(workspace.anchor))
    return protected


def _resolve_target(target: str, *, cwd: Path, home: Path) -> Path | None:
    text = target.strip().strip("\"'")
    if not text:
        return None
    text = _TRAILING_WILDCARD.sub("", text) or "."
    if any(ch in text for ch in "*?["):
        return None  # a pattern below a folder (src/*.tmp) never names the folder itself
    match = HOME_SPELLINGS.match(text)
    if match:
        rest = text[match.end() :].lstrip("\\/")
        return _resolved(home / rest) if rest else home
    match = CWD_SPELLINGS.match(text)
    if match:
        rest = text[match.end() :].lstrip("\\/")
        return _resolved(cwd / rest) if rest else _resolved(cwd)
    candidate = Path(text)
    if not candidate.is_absolute() and not re.match(r"^[A-Za-z]:", text):
        candidate = cwd / candidate
    return _resolved(candidate)
