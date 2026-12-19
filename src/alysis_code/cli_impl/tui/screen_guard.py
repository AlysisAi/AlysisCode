"""Keep stray output off the terminal while a full-screen view owns it.

A full-screen view redraws only the cells it knows have changed. Anything else written to
the same terminal moves the cursor or scrolls the screen without the view knowing, and
every later frame lands in the wrong place: doubled lines, leftover text, broken borders.

Such output has many sources: Python's last-resort logging handler, ``warnings``, a
library's own ``print``, native code, a child process that inherited the error stream.
They share one destination, the process's error stream, so that is what moves here: to a
private log file for as long as the view is open, and back when it closes.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path

_MAX_LOG_BYTES = 1_000_000
_STDERR_FD = 2


def screen_log_path() -> Path:
    """Where output that would have landed on an open full-screen view goes."""

    from ...config import default_sessions_dir

    return default_sessions_dir().parent / "logs" / "terminal.log"


def _open_log(path: Path) -> int:
    """Open the private log for appending, or the null device when it cannot be used.

    An unwritable log must never bring the output back to the screen or stop the view.
    """

    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            if path.stat().st_size > _MAX_LOG_BYTES:
                os.replace(path, path.with_suffix(".previous.log"))
        return os.open(path, flags, 0o600)
    except OSError:
        return os.open(os.devnull, os.O_WRONLY)


def _terminal_error_fds() -> list[int]:
    """The error-stream descriptors that write to a terminal.

    A stream the person already redirected (``alysis 2>errors.txt``) cannot disturb the
    view, so it is left where they sent it.
    """

    candidates = [_STDERR_FD]
    with contextlib.suppress(AttributeError, OSError, ValueError):
        candidates.append(sys.stderr.fileno())
    found: list[int] = []
    for fd in dict.fromkeys(candidates):
        with contextlib.suppress(OSError):
            if os.isatty(fd):
                found.append(fd)
    return found


def _flush_stderr() -> None:
    with contextlib.suppress(AttributeError, OSError, ValueError):
        sys.stderr.flush()


def _redirect(fds: list[int], log_path: Path) -> list[tuple[int, int]]:
    """Point ``fds`` at the log and return what each one was, so it can be put back."""

    saved: list[tuple[int, int]] = []
    log_fd = _open_log(log_path)
    try:
        for fd in fds:
            original = os.dup(fd)
            try:
                os.dup2(log_fd, fd)
            except OSError:
                os.close(original)
                raise
            saved.append((fd, original))
    except OSError:
        # Out of descriptors: the view still opens, as it did without the guard.
        _restore(saved)
        return []
    finally:
        os.close(log_fd)
    return saved


def _restore(saved: list[tuple[int, int]]) -> None:
    for fd, original in reversed(saved):
        try:
            with contextlib.suppress(OSError):
                os.dup2(original, fd)
        finally:
            os.close(original)


@contextlib.contextmanager
def terminal_reserved_for_screen(log_path: Path | None = None) -> Iterator[None]:
    """Send the error stream to the log while the enclosed full-screen view runs."""

    fds = _terminal_error_fds()
    _flush_stderr()
    saved = _redirect(fds, log_path or screen_log_path()) if fds else []
    try:
        yield
    finally:
        _flush_stderr()
        _restore(saved)


__all__ = ["screen_log_path", "terminal_reserved_for_screen"]
