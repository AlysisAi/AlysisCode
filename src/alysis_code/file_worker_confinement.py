"""How a file worker is held where no sandbox of its own holds it.

Bubblewrap shows the worker the owl's folder and what the worker itself runs on, and nothing else.
In a host's own sandbox that lets the Engine start no second one (sandbox_settings.
host_sandbox_holds_engine) the worker would see every file the Engine sees. Two rules take the
place of the mounts:

- The worker runs only Alysis's own code, so it can hold itself: it opens and lists nothing that
  Bubblewrap would not have shown it, whatever a link in the folder points at. Whether a path that
  it is pointed at exists can still show, since Python announces no such look.
- The programs it runs can't be held like that. A repository's own files can point Git at any other
  file, so Git never sees the folder as a repository and applies patches from an empty one of the
  worker's. ripgrep follows no link to a file it searches, and reads no ignore files.
"""

from __future__ import annotations

import errno
import json
import os
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

# Set by the launcher for such a worker alone: the paths it may open, as a JSON list.
_PATHS_ENV = "ALYSIS_FILE_WORKER_PATHS"
# From the /dev that Bubblewrap makes.
_DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom")
_confined = False


def worker_is_confined() -> bool:
    """Whether this process is a file worker that holds itself."""
    return _confined


def confined_worker_environment(bwrap_args: list[str]) -> dict[str, str]:
    """What holds a worker to the paths these Bubblewrap arguments mount, for its environment."""
    options = ("--bind", "--ro-bind", "--bind-try", "--ro-bind-try")
    paths = [bwrap_args[index + 1] for index, item in enumerate(bwrap_args) if item in options]
    return {
        _PATHS_ENV: json.dumps(list(dict.fromkeys(paths))),
        # The Engine's own PATH can lead into a folder the owl writes to.
        "PATH": os.defpath,
        "GIT_DIR": os.devnull,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


def confine_file_worker() -> None:
    """Hold this process to the launcher's paths, where it set any."""
    global _confined
    raw = os.environ.pop(_PATHS_ENV, None)
    if raw is None:
        return
    sys.addaudithook(_opens_only((*json.loads(raw), *_DEVICES)))
    _confined = True


_LOOKS_INTO = ("open", "os.listdir", "os.scandir", "alysis.file_walk")


def _opens_only(paths: Iterable[str]) -> Callable[[str, tuple[Any, ...]], None]:
    places = tuple({Path(path).resolve() for path in paths})

    def check(event: str, args: tuple[Any, ...]) -> None:
        if event not in _LOOKS_INTO or not isinstance(args[0], str | bytes | os.PathLike):
            return
        name = os.fsdecode(args[0])
        flags = args[2] if event == "open" and isinstance(args[2], int) else 0
        # host_file_handles walks down from the top by descriptors and follows no link on the way.
        # It announces the whole path first (alysis.file_walk), which is checked like any other.
        if name == os.sep and flags & os.O_DIRECTORY:
            return
        if flags & os.O_NOFOLLOW and os.sep not in name and name != os.pardir:
            return
        target = Path(os.path.realpath(name))
        if not any(target.is_relative_to(place) for place in places):
            raise PermissionError(errno.EACCES, "Outside the folders of this step", name)

    return check


def empty_repository(folder: Path) -> Path:
    """A repository without settings, in a new folder of the worker's own."""
    for name in ("objects", "refs"):
        (folder / name).mkdir(parents=True)
    (folder / "HEAD").write_text("ref: refs/heads/none\n", encoding="utf-8")
    return folder
