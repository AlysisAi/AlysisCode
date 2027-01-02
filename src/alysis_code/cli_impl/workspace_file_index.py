"""Bounded, background-only workspace discovery for composer path references."""

from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ..bounded_capture import run_capture
from ..git_safe import (
    build_git_cmd,
    build_git_process_env,
    check_ignore_input,
    check_ignore_output,
)
from ..patient_wait import PatientLimit, stopping_with
from ..process_reaping import CommandCancelledError
from ..tools.fs import ALSO_PERSONAL_DIR_NAMES, holds_few_files

GENERATED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        "dist",
        "build",
        "coverage",
        ".next",
        ".alysis",
    }
)
# Names that are ordinary words too: with files that Git tracks, such a folder is the
# project's own, whatever its size.
_OWN_IF_TRACKED = ALSO_PERSONAL_DIR_NAMES | {"coverage"}


# A look normally ends after the first time. On a busy PC even a small folder can need more.
SCAN_SECONDS = 4.0
LONGER_SCAN_SECONDS = 15.0
_ENTRIES_PER_QUESTION = 1_000
# So long an unfinished scan can still go on. After that, too much of it may have changed.
_UNFINISHED_SECONDS = 120.0


@dataclass(frozen=True)
class FileIndexSnapshot:
    paths: tuple[str, ...] = ()
    visited: int = 0
    truncated: bool = False
    unavailable: bool = False
    out_of_time: bool = False
    # How far the look came, and where the next one goes on when this one ran out of time.
    progress: int = 0
    rest: _Rest | None = field(default=None, compare=False, repr=False)


@dataclass
class _Rest:
    """An unfinished look: what it has found, and what is still to do."""

    pending: deque[tuple[Path, int]]
    paths: list[str] = field(default_factory=list)
    visited: int = 0
    truncated: bool = False
    in_repository: bool | None = None
    tracked: set[str] | None = None
    # Folders named like a program's output, for which Git has to say whose they are.
    put_aside: deque[tuple[Path, str, int]] = field(default_factory=deque)
    # Read, but not yet judged by Git; and the names already read of the first pending folder.
    batch: list[tuple[Path, str, int | None]] = field(default_factory=list)
    names_read: set[str] = field(default_factory=set)
    answers: int = 0


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _folders_of(listed: bytes) -> set[str]:
    """Every folder above the files that ``git ls-files -z`` names."""
    folders: set[str] = set()
    for raw in listed.split(b"\0"):
        folder = _composed(os.fsdecode(raw)).rpartition("/")[0]
        while folder and folder not in folders:
            folders.add(folder)
            folder = folder.rpartition("/")[0]
    return folders


def _composed(path: str) -> str:
    # On macOS Git gives accented names back composed, whatever the disk says. On Windows its
    # index can differ from the disk in upper and lower case.
    return unicodedata.normalize("NFC", path).casefold()


def scan_workspace(
    root: Path,
    *,
    max_entries: int = 20_000,
    max_depth: int = 24,
    max_seconds: float = SCAN_SECONDS,
    cancelled=lambda: False,
    resume: _Rest | None = None,
) -> FileIndexSnapshot:
    """Scan at most max_entries directory entries, never following a link.

    Git supplies exact ignore semantics (including nested rules and exclusions).
    A temporary bare Git directory supplies those semantics for non-Git folders.
    If Git is unavailable, fail closed rather than expose ignored files.
    A folder named like a program's output is left out, unless it is likely the person's own:
    a ``build`` or ``dist`` with a few files, or one with files that Git tracks. The latter come
    last, with the entries and the time that are left, so that they cost no other file its place.

    ``resume`` is the ``rest`` of a look at the same folder that ran out of time.
    """
    deadline = time.monotonic() + max_seconds
    env = build_git_process_env()
    options: list[str] = []
    scan = resume or _Rest(deque([(root, 0)]))

    def run(args, data=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or cancelled():
            raise TimeoutError
        allowed = min(remaining, max_seconds / 2)
        with stopping_with(cancelled):
            return run_capture(
                args, env=env, limit=PatientLimit(quiet_s=allowed, longest_s=allowed), input=data
            )

    def snapshot(**why) -> FileIndexSnapshot:
        return FileIndexSnapshot(
            tuple(sorted(scan.paths, key=lambda p: (p.casefold(), p))),
            scan.visited,
            scan.truncated or bool(why),
            progress=scan.visited + scan.answers,
            **why,
        )

    def read_folders() -> None:
        """Fill the batch from the pending folders."""
        while scan.pending and scan.visited < max_entries:
            if len(scan.batch) >= _ENTRIES_PER_QUESTION:
                return
            directory, depth = scan.pending[0]
            try:
                # Recheck queued paths: a directory may have become a junction.
                if not _is_link(directory) and directory.resolve().is_relative_to(root):
                    read_folder(directory, depth)
            except TimeoutError:
                raise
            except OSError:
                if directory == root:
                    raise
                # Removed meanwhile, or not open to this account. The others still count.
                scan.truncated = True
            scan.pending.popleft()
            scan.names_read = set()

    def read_folder(directory: Path, depth: int) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name in scan.names_read:
                    continue
                if scan.visited >= max_entries:
                    scan.truncated = True
                    return
                if cancelled() or time.monotonic() >= deadline:
                    raise TimeoutError
                scan.visited += 1
                scan.names_read.add(entry.name)
                path = Path(entry.path)
                try:
                    if _is_link(path):
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if (
                        is_dir
                        and entry.name in GENERATED_DIRS
                        and entry.name not in _OWN_IF_TRACKED
                    ):
                        continue
                    if not is_dir and not entry.is_file(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                rel = path.relative_to(root).as_posix() + ("/" if is_dir else "")
                scan.batch.append((path, rel, depth + 1 if is_dir else None))

    def judge_batch() -> bool:
        """Keep what Git doesn't ignore. One question to Git for the entries of many folders:
        every start of Git costs time, most of all on a busy computer."""
        asked = [rel for _, rel, _ in scan.batch]
        result = run(
            build_git_cmd(root, [*options, "check-ignore", "--no-index", "--stdin", "-z"]),
            check_ignore_input(asked),
        )
        if result.returncode not in (0, 1):
            return False
        scan.answers += 1
        ignored = check_ignore_output(result.stdout, asked)
        batch, scan.batch = scan.batch, []
        for path, rel, inside in batch:
            if rel.rstrip("/") in ignored:
                continue
            if inside is not None and path.name in GENERATED_DIRS:
                if not (path.name in ALSO_PERSONAL_DIR_NAMES and holds_few_files(path)):
                    # Without a repository nobody can say whose it is.
                    if scan.in_repository:
                        scan.put_aside.append((path, rel, inside))
                    continue
            take(path, rel, inside)
        return True

    def take(path: Path, rel: str, inside: int | None) -> None:
        scan.paths.append(rel)
        if inside is None:
            return
        if inside <= max_depth:
            scan.pending.append((path, inside))
        else:
            scan.truncated = True

    def take_tracked_folder() -> None:
        if scan.tracked is None:
            patterns = [f":(glob,icase)**/{name}/**" for name in sorted(_OWN_IF_TRACKED)]
            listed = run(build_git_cmd(root, ["ls-files", "-z", "--", *patterns]))
            # Without an answer the folder stays out, and the list says that it isn't whole.
            scan.truncated |= listed.returncode != 0
            scan.tracked = _folders_of(listed.stdout) if listed.returncode == 0 else set()
            scan.answers += 1
        path, rel, inside = scan.put_aside.popleft()
        if _composed(rel.rstrip("/")) in scan.tracked:
            take(path, rel, inside)

    try:
        root = root.resolve(strict=True)
        if not root.is_dir():
            return FileIndexSnapshot(unavailable=True)
        if resume is None:
            scan.pending = deque([(root, 0)])
        with tempfile.TemporaryDirectory(prefix="alysis-mention-git-") as scratch:
            if scan.in_repository is None:
                probe = run(build_git_cmd(root, ["rev-parse", "--git-dir"]))
                scan.in_repository = probe.returncode == 0
                scan.answers += 1
            if not scan.in_repository:
                initialized = run(build_git_cmd(root, ["init", "--bare", "--quiet", scratch]))
                if initialized.returncode != 0:
                    return FileIndexSnapshot(unavailable=True)
                options = [f"--git-dir={scratch}", f"--work-tree={root}"]
            while scan.pending or scan.batch or scan.put_aside:
                if scan.pending or scan.batch:
                    read_folders()
                    if scan.batch and not judge_batch():
                        return FileIndexSnapshot(visited=scan.visited, unavailable=True)
                else:
                    take_tracked_folder()
                if scan.visited >= max_entries:
                    break
            scan.truncated |= bool(scan.pending or scan.put_aside) or scan.visited >= max_entries
    except (subprocess.TimeoutExpired, TimeoutError, CommandCancelledError):
        return snapshot(out_of_time=True, rest=scan)
    except (OSError, ValueError):
        return FileIndexSnapshot(visited=scan.visited, unavailable=True)
    return snapshot()


class WorkspaceFileIndex:
    """One-root cache; lookups never touch disk, scans run on one worker.

    Root switches and expiration discard the old snapshot immediately. Call
    invalidate after known filesystem changes. Otherwise refresh after ttl seconds,
    or after as long as the scan took if that is more. A scan that ran out of time goes on
    where it stopped when more of it is asked for; what it has found is there meanwhile.
    A root that needed one longer look gets that time from the start; a cancelled scan ends
    its running Git.
    """

    def __init__(self, *, ttl: float = 5.0, scanner=scan_workspace) -> None:
        self._ttl = ttl
        self._scanner = scanner
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="file-mentions")
        self._lock = threading.Lock()
        self._root: str | None = None
        self._future: Future | None = None
        self._expires = 0.0
        self._generation = 0
        self._found: FileIndexSnapshot | None = None  # By the looks before the running one.
        self._stuck = False
        self._spent = 0.0
        self._needs_longer = False

    def _request(self, root: Path, *, after: FileIndexSnapshot | None = None) -> Future:
        """The scan of ``root``; it goes on if ``after`` is still the newest result."""
        key = os.path.normcase(os.path.abspath(root))
        with self._lock:
            finished = self._future is not None and self._future.done()
            go_on = (
                after is not None
                and key == self._root
                and finished
                and not self._future.cancelled()
                and self._future.exception() is None
                and self._future.result() is after
                and after.out_of_time
                and not self._stuck
            )
            if go_on:
                self._found = after
                self._future = None
            elif key != self._root or (finished and time.monotonic() >= self._expires):
                self._drop()
                if key != self._root:
                    self._needs_longer = False
                self._root = key
            if self._future is None:
                self._future = self._executor.submit(
                    self._look, Path(root), self._generation, self._found
                )
            return self._future

    def _look(
        self, root: Path, generation: int, before: FileIndexSnapshot | None
    ) -> FileIndexSnapshot:
        longer = before is not None or self._needs_longer
        options = {"max_seconds": LONGER_SCAN_SECONDS} if longer else {}
        if before is not None and before.rest is not None:
            options["resume"] = before.rest
        started = time.monotonic()
        value = self._scanner(root, cancelled=lambda: generation != self._generation, **options)
        ended = time.monotonic()
        with self._lock:
            if generation == self._generation:
                self._spent += ended - started
                self._expires = ended + max(self._ttl, self._spent)
                # The longer time without a step forward: the next look would end the same way.
                self._stuck = longer and value.progress <= (before.progress if before else 0)
                if value.rest is not None and not self._stuck:
                    self._expires = max(self._expires, ended + _UNFINISHED_SECONDS)
                # What one longer look isn't enough for shows its first part sooner.
                self._needs_longer = (
                    longer and not value.out_of_time and self._spent <= LONGER_SCAN_SECONDS
                )
        return value

    def _drop(self) -> None:
        self._generation += 1
        if self._future is not None:
            self._future.cancel()
        self._future = None
        self._found = None
        self._stuck = False
        self._spent = 0.0

    def cached(self, root: Path) -> FileIndexSnapshot:
        future = self._request(root)
        if future.done() and not future.cancelled():
            return future.result()
        return self._found or FileIndexSnapshot()

    async def ready(
        self, root: Path, *, after: FileIndexSnapshot | None = None
    ) -> FileIndexSnapshot:
        """What is found, as soon as there is something. Pass a result that ran out of time
        to wait for more; the same result comes back when there is no more to come."""
        future = self._request(root, after=after)
        found = self._found
        if after is None and found is not None and not future.done():
            return found
        result = await asyncio.shield(asyncio.wrap_future(future))
        with self._lock:
            return result if future is self._future else FileIndexSnapshot()

    def invalidate(self) -> None:
        with self._lock:
            self._drop()

    def close(self) -> None:
        self.invalidate()
        self._executor.shutdown(wait=False, cancel_futures=True)
