"""Which files of a project need not be read for a chat's first restore point.

Opening a file can cost far more than reading it: a virus scanner looks at each one first, which took
a quarter of an hour for a project of 11,000 files on Windows. Two places know what most of them
hold: the restore points of another chat of the same project, and the project's own Git repository.

Both keep, next to each file, what the disk said about it when it was read: size, times and, where
the system has them, its number and owner. As long as the disk says the same, Git takes the file for
unchanged, and so do restore points from a chat's second message on. This module applies that rule
to the first one. It names a file only when its exact bytes are certain. Every other one is read.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import IO, NamedTuple

from ..git_safe import build_git_cmd, build_git_process_env
from ..patient_wait import PatientLimit, report_progress
from ..process_reaping import run_patiently

# A file changed shortly before its list was written could have changed again without its time showing
# it. Disks that keep no fractions of a second count time in steps of up to two seconds, others in
# hundredths or finer. A fresh clone is one long list of files written just before.
_COARSE_STEP_NS = 3_000_000_000
_FINE_STEP_NS = 100_000_000
_REGULAR = {"100644", "100755"}
# Flags that make Git say "unchanged" without looking: assume-unchanged and skip-worktree, and a file
# that is only announced.
_NOT_LOOKED_AT = 0x8000 | 0x40000000 | 0x20000000
_ENTRY = re.compile(
    rb"(?P<mode>[0-7]{6}) (?P<oid>[0-9a-f]{40,64}) (?P<stage>[0-3])\t(?P<path>[^\0]+)\0"
    rb"\s*ctime: (?P<ctime>\d+):(?P<ctime_ns>\d+)\s+mtime: (?P<mtime>\d+):(?P<mtime_ns>\d+)"
    rb"\s+dev: (?P<dev>\d+)\s+ino: (?P<ino>\d+)\s+uid: (?P<uid>\d+)\s+gid: (?P<gid>\d+)"
    rb"\s+size: (?P<size>\d+)\s+flags: (?P<flags>[0-9a-f]+)\n"
)
# Settings under which Git stores something else than the file's bytes, apart from line ends.
_CONVERTING = ("filter", "ident", "working-tree-encoding")
_BATCH_FILES = 8000
_BATCH_BYTES = 16 * 1024 * 1024


class KnownFile(NamedTuple):
    """A file as an index of Git describes it."""

    mode: str
    oid: str
    # ctime, its fraction, mtime, its fraction, dev, ino, uid, gid
    stat: tuple[int, ...]
    size: int

    def is_as_on_disk(self, found: os.stat_result) -> bool:
        if not stat.S_ISREG(found.st_mode) or self.size != found.st_size:
            return False
        if os.name != "nt" and bool(found.st_mode & stat.S_IXUSR) != (self.mode == "100755"):
            return False
        return self.stat[2:4] == (
            found.st_mtime_ns // 1_000_000_000 & 0xFFFFFFFF,
            found.st_mtime_ns % 1_000_000_000,
        )


def as_known_file(mode: str, oid: str, found: os.stat_result) -> KnownFile:
    """The entry Git itself would write for a file that it finds like this."""
    if os.name == "nt":
        # There, Git notes when the file was made, and neither its number nor its owner.
        changed, place = getattr(found, "st_birthtime_ns", found.st_ctime_ns), (0, 0, 0, 0)
    else:
        changed = found.st_ctime_ns
        place = (found.st_dev, found.st_ino, found.st_uid, found.st_gid)
    times = (*divmod(changed, 1_000_000_000), *divmod(found.st_mtime_ns, 1_000_000_000))
    return KnownFile(mode=mode, oid=oid, stat=(*times, *place), size=found.st_size)


def read_index(
    source: Path, copy: Path, run: Callable[[list[str], dict[str, str]], bytes]
) -> dict[str, KnownFile]:
    """What the index ``source`` knows about its files. ``run`` runs a Git command that uses it.

    Git replaces an index as a whole, so what is read through one handle belongs together, and the
    copy can't change while Git lists it.
    """
    with source.open("rb") as handle:
        written = os.fstat(handle.fileno()).st_mtime_ns
        copy.write_bytes(handle.read())
    listed = run(["ls-files", "--stage", "--debug", "-z"], {"GIT_INDEX_FILE": os.fspath(copy)})
    known: dict[str, KnownFile] = {}
    position = 0
    while position < len(listed):
        entry = _ENTRY.match(listed, position)
        if entry is None:
            return {}  # This Git writes the list in another way.
        position = entry.end()
        mode = entry["mode"].decode("ascii")
        times = [int(entry[name]) for name in ("ctime", "ctime_ns", "mtime", "mtime_ns")]
        if (
            mode in _REGULAR
            and entry["stage"] == b"0"
            and not int(entry["flags"], 16) & _NOT_LOOKED_AT
            and times[2] * 1_000_000_000
            + times[3]
            + (_FINE_STEP_NS if times[3] else _COARSE_STEP_NS)
            < written
        ):
            owner = [int(entry[name]) for name in ("dev", "ino", "uid", "gid")]
            known[entry["path"].decode("utf-8", errors="surrogateescape")] = KnownFile(
                mode=mode,
                oid=entry["oid"].decode("ascii"),
                stat=(*times, *owner),
                size=int(entry["size"]),
            )
    return known


def write_index(target: Path, files: dict[str, KnownFile], hash_name: str) -> None:
    """Write an index of Git that holds ``files``. (Git's own commands can't: they read each file.)"""
    entries = sorted((os.fsencode(path), known) for path, known in files.items())
    content = bytearray(b"DIRC" + (2).to_bytes(4, "big") + len(entries).to_bytes(4, "big"))
    for path, known in entries:
        start = len(content)
        numbers = (*known.stat[:6], int(known.mode, 8), *known.stat[6:], known.size)
        for number in numbers:
            content += (number & 0xFFFFFFFF).to_bytes(4, "big")
        content += bytes.fromhex(known.oid)
        content += min(len(path), 0xFFF).to_bytes(2, "big") + path
        content += b"\0" * (8 - (len(content) - start) % 8)
    content += hashlib.new(hash_name, content, usedforsecurity=False).digest()
    target.write_bytes(content)


class ProjectRepository:
    """The project's own repository. It is only read, and no program that it names is started."""

    def __init__(self, root: Path, *, limit: PatientLimit) -> None:
        self._root = root
        self._limit = limit

    def _run(
        self,
        args: list[str],
        env: dict[str, str] | None = None,
        *,
        stdin: bytes | None = None,
        stdout: IO[bytes] | None = None,
    ) -> bytes:
        # Without GIT_NO_REPLACE_OBJECTS, Git can give another file's content for a name.
        process_env = {**build_git_process_env(), "GIT_NO_REPLACE_OBJECTS": "1", **(env or {})}
        result = run_patiently(
            build_git_cmd(self._root, args, env=process_env),
            limit=self._limit,
            input=stdin,
            **({} if stdout is None else {"stdout": stdout}),
            env=process_env,
        )
        report_progress()
        if result.returncode != 0:
            raise subprocess.CalledProcessError(result.returncode, args[0])
        return result.stdout

    def files(self, copy: Path) -> dict[str, KnownFile]:
        index = os.fsdecode(self._run(["rev-parse", "--git-path", "index"]).rstrip(b"\r\n"))
        return read_index(self._root / index, copy, self._run)

    def kept_as_on_disk(self, files: dict[str, KnownFile]) -> tuple[list[str], list[str]]:
        """Those of ``files`` that Git keeps byte for byte, and those with only the CRs taken away."""
        converted = self._converted(files)
        paths = [path for path in files if path not in converted]
        asked = "".join(f"{files[path].oid}\n" for path in paths).encode("ascii")
        answer = self._run(["cat-file", "--batch-check"], stdin=asked).splitlines()
        same: list[str] = []
        changed: list[str] = []
        for path, line in zip(paths, answer, strict=True):
            _name, kind, *size = line.split(b" ")
            if kind == b"blob":  # otherwise "<name> missing"
                (same if int(size[0]) == files[path].size else changed).append(path)
        return same, changed

    def pack(self, names: Iterable[str], target: IO[bytes]) -> None:
        """Write a pack of Git that holds exactly the contents ``names`` into ``target``.

        They are copied the way they lie in the repository, so it takes little more than their
        packed size. Whoever takes them in has to check them.
        """
        settings = ["-c", "pack.packSizeLimit=0", "-c", "pack.compression=1"]
        asked = "".join(f"{name}\n" for name in names).encode("ascii")
        self._run(
            [*settings, "pack-objects", "--quiet", "--window=0", "--stdout"],
            stdin=asked,
            stdout=target,
        )

    def exact_contents(
        self, paths: list[str], files: dict[str, KnownFile]
    ) -> list[tuple[str, bytes]]:
        """The bytes of the files ``paths`` where they are certain."""
        asked = "".join(f"{files[path].oid}\n" for path in paths).encode("ascii")
        answer = self._run(["cat-file", "--batch"], stdin=asked)
        found: list[tuple[str, bytes]] = []
        position = 0
        for path in paths:
            end = answer.index(b"\n", position)
            header = answer[position:end].split(b" ")
            position = end + 1
            if len(header) != 3:  # "<name> missing"
                continue
            stored = answer[position : position + int(header[2])]
            position += len(stored) + 1
            if header[1] == b"blob" and _name_of(stored, files[path].oid) == files[path].oid:
                content = _as_on_disk(stored, files[path].size)
                if content is not None:
                    found.append((path, content))
        return found

    def _converted(self, files: Iterable[str]) -> set[str]:
        asked = b"".join(os.fsencode(path) + b"\0" for path in files)
        fields = self._run(["check-attr", "-z", "--stdin", *_CONVERTING], stdin=asked).split(b"\0")
        return {
            os.fsdecode(path)
            for path, value in zip(fields[:-1:3], fields[2::3], strict=True)
            if value not in (b"unspecified", b"unset")
        }


def _as_on_disk(stored: bytes, size: int) -> bytes | None:
    """The bytes of a file of ``size`` that Git keeps as ``stored``, or None if they are uncertain.

    Git only ever takes away the CR of a CRLF. With the same size it took none away. If as many are
    missing as there are lines, it took one from each. Anything in between leaves open from which.
    """
    if len(stored) == size:
        return stored
    if len(stored) + stored.count(b"\n") == size:
        return stored.replace(b"\n", b"\r\n")
    return None


def _name_of(content: bytes, like: str) -> str:
    digest = hashlib.new("sha1" if len(like) == 40 else "sha256", usedforsecurity=False)
    digest.update(b"blob %d\0" % len(content))
    digest.update(content)
    return digest.hexdigest()


def in_batches(paths: list[str], files: dict[str, KnownFile]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for path in paths:
        if batch and (len(batch) >= _BATCH_FILES or size + files[path].size > _BATCH_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += files[path].size
    if batch:
        yield batch
