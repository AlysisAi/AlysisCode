"""Cheap checks for whether a folder can belong to a Git repository."""

from __future__ import annotations

import os
from pathlib import Path


def git_listing_may_apply(root: Path) -> bool:
    """Avoid process startup only when no repository can be discovered.

    A Git indirection file, bare repository, inherited Git location, or an
    unreadable ancestor still requires Git's own decision. Do not cache this:
    the second snapshot must observe changes to repository metadata too.
    """
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        return True
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return True
    for directory in (root, *root.parents):
        for name in (".git", "HEAD"):
            try:
                (directory / name).lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return True
            return True
    return False
