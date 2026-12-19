"""When a Bubblewrap sandbox has ended, and the folders reserved for it.

A command's reserved ``.git`` and ``.alysis`` may be given back only once
nothing in its sandbox runs any more: a process left behind could otherwise
take the name. The engine asks this for its foreground and background commands.
"""

from __future__ import annotations

import errno
import json
import os
import select
from collections.abc import Iterable
from pathlib import Path

Reserved = tuple[Path, int]  # a folder, and the descriptor that holds its shared lock


def sandbox_ended(report: int, *, timeout_s: float = 5.0) -> bool:
    """Whether the sandbox that ``bwrap --info-fd`` described, and all in it, is gone.

    bwrap returns with the command's exit code, an instant before what the
    command left behind is stopped. The sandbox's first process ends only after
    every other one in it.
    """
    try:
        os.set_blocking(report, False)
        text = os.read(report, 65536)
        if not text:
            return True  # bwrap stopped before it started a sandbox
        first = int(json.loads(text)["child-pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    try:
        process = os.pidfd_open(first)
    except AttributeError:
        return False
    except OSError as exc:
        # EINVAL: it has ended, and only its number is still in use somewhere.
        return exc.errno in {errno.ESRCH, errno.EINVAL}
    try:
        return bool(select.select([process], [], [], timeout_s)[0])
    finally:
        os.close(process)


def give_back(reserved: Iterable[Reserved]) -> None:
    """Remove the reserved folders that are still empty and that no other command holds."""
    import fcntl

    for path, descriptor in reserved:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.rmdir()
        except OSError:
            pass  # still in use, or no longer empty
