"""The small ``/etc`` that hardened Bubblewrap commands get.

Its files are bind-mounted into the sandbox by name, so whoever can change them
or their folder decides which users, hosts and DNS servers a command sees, and
can replace a file with a link to any file on the computer for the next command
to read. They therefore live in a folder that only the current user (or root)
can change, and that no sandboxed command can reach:

* ``alysis-code-<uid>`` in the temporary directory, created with mode 0700 and
  used only while it is a real directory, owned by this user and closed to
  others. Every folder above it must belong to this user or root and be closed
  to others, or be sticky like ``/tmp``.
* If someone else has taken that name first (a folder, a file or a symlink), a
  new folder with a random name is created beside it instead, once per process.
* If no temporary directory is safe, Alysis's own data folder is used.
* A candidate inside a folder the command is given (its project, another
  granted folder, a server job's folder), by any name, is skipped, even when
  the command may only read it: the same folder can be writable in another
  command. This covers a ``TMPDIR`` inside the project, a project that holds
  ``TMPDIR``, and a temporary directory that falls back to the current folder.

Root and every other user therefore never share these files, whichever of them
runs a command first, and no command can change what the next one gets.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import tempfile
import threading
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger(__name__)

_VALID_NETWORK = {"off", "on"}
_PRIVATE_DIR_MODE = 0o700
_FILE_MODE = 0o644
_WRITABLE_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH

_fallback_lock = threading.Lock()
# The folder with a random name tried in this process when the usual name was
# taken, or None when that try did not give a private folder.
_fallback_dirs: dict[tuple[str, int | None], Path | None] = {}


class _SandboxFolders:
    """The folders a sandboxed command is given, by real path and by identity.

    Identity also recognizes a folder reached through another mount of it.
    """

    def __init__(self, folders: Iterable[str | os.PathLike[str]]) -> None:
        self._paths: set[Path] = set()
        self._identities: set[tuple[int, int]] = set()
        for folder in folders:
            real = Path(os.path.realpath(folder))
            self._paths.add(real)
            try:
                info = os.stat(real)
            except OSError:
                # Bubblewrap can't mount what can't be examined; the path
                # above still counts.
                continue
            self._identities.add((info.st_dev, info.st_ino))

    def holds(self, directory: Path) -> bool:
        """Whether *directory* is one of the folders or inside one."""
        for folder in (directory, *directory.parents):
            if folder in self._paths:
                return True
            try:
                info = os.lstat(folder)
            except FileNotFoundError:
                continue  # not made yet, so nobody was given it
            except OSError:
                return True  # unknown, so not safe
            if (info.st_dev, info.st_ino) in self._identities:
                return True
        return False


def write_if_changed(path: Path, content: str | bytes) -> None:
    """Write *content* to *path* by replacing the file, never by following a link."""
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None and stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == _FILE_MODE:
        try:
            if path.read_bytes() == data:
                return
        except OSError:
            pass
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, _FILE_MODE)
        # A command that is running keeps the file it was given.
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _resolve_uid_gid() -> tuple[int, int]:
    uid = 0
    gid = 0
    if hasattr(os, "getuid"):
        try:
            uid = int(os.getuid())
        except OSError:
            uid = 0
    if hasattr(os, "getgid"):
        try:
            gid = int(os.getgid())
        except OSError:
            gid = 0
    return uid, gid


def _effective_uid() -> int | None:
    """The owner of the files this process creates; ``None`` where there is none."""
    geteuid = getattr(os, "geteuid", None)
    return int(geteuid()) if geteuid is not None else None


def _trusted_directory(candidate: str | os.PathLike[str], euid: int | None) -> Path | None:
    """Return *candidate*'s real path if no other user can replace anything on it."""
    try:
        real = Path(os.path.realpath(candidate, strict=True))
        for directory in (real, *real.parents):
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                return None
            if euid is None:
                continue
            if info.st_uid not in (0, euid):
                return None
            # Others may write to a sticky folder such as /tmp, but only an
            # entry's owner, the folder's owner and root can rename the entry.
            if info.st_mode & _WRITABLE_BY_OTHERS and not info.st_mode & stat.S_ISVTX:
                return None
    except (OSError, ValueError):
        return None
    return real


def _claim_private_dir(path: Path, euid: int | None) -> bool:
    """Make *path* a folder only this user can change, or report that it isn't one.

    A folder, file or symlink that someone else put there first is left alone.
    """
    try:
        os.mkdir(path, _PRIVATE_DIR_MODE)
    except FileExistsError:
        pass
    except OSError:
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if euid is None:
        return True
    # A folder that others could write to may hold files they put there.
    if info.st_uid != euid or info.st_mode & _WRITABLE_BY_OTHERS:
        return False
    if stat.S_IMODE(info.st_mode) != _PRIVATE_DIR_MODE:
        try:
            os.chmod(path, _PRIVATE_DIR_MODE)
        except OSError:
            return False
    return True


def _claim_private_tree(base: Path, mode: str, euid: int | None) -> Path | None:
    etc_dir = base / "bwrap-etc" / mode
    for directory in (base, etc_dir.parent, etc_dir):
        if not _claim_private_dir(directory, euid):
            return None
    return etc_dir


def _fallback_etc_dir(
    parent: Path, usual: Path, mode: str, euid: int | None, label: str
) -> Path | None:
    """Use a new folder with a random name in *parent*, tried once per process.

    Where a new folder isn't private either (its owner is changed, as with root
    on NFS, or not kept, as on FAT or some FUSE file systems), every later call
    goes on to the next candidate instead of making another folder.
    """
    key = (os.fspath(parent), euid)
    with _fallback_lock:
        if key in _fallback_dirs:
            known = _fallback_dirs[key]
            return None if known is None else _claim_private_tree(known, mode, euid)
        try:
            base = Path(tempfile.mkdtemp(prefix=f"alysis-code-{label}-", dir=parent))
        except OSError as exc:
            _fallback_dirs[key] = None
            logger.warning(
                "%s belongs to someone else or is open to other users, and no folder could be "
                "made beside it for the Bubblewrap sandbox's /etc files: %s",
                usual,
                exc,
            )
            return None
        etc_dir = _claim_private_tree(base, mode, euid)
        _fallback_dirs[key] = None if etc_dir is None else base
    if etc_dir is None:
        logger.warning(
            "%s belongs to someone else or is open to other users, and the new folder %s isn't "
            "private either, so the Bubblewrap sandbox's /etc files are not kept in %s.",
            usual,
            base,
            parent,
        )
    else:
        logger.warning(
            "%s belongs to someone else or is open to other users, so the Bubblewrap sandbox's "
            "/etc files are in %s instead.",
            usual,
            base,
        )
    return etc_dir


def _alysis_data_dir() -> Path | None:
    """Alysis's data folder, creating what is missing with mode 0700.

    The XDG base directory specification asks for 0700, and folders created
    with the user's umask (0775 for umask 002) would be open to their group.
    """
    from .config import _data_dir

    try:
        data_dir = Path(os.path.abspath(_data_dir().expanduser()))
        missing = [path for path in (data_dir, *data_dir.parents) if not os.path.lexists(path)]
        for directory in reversed(missing):
            with contextlib.suppress(FileExistsError):  # made at the same time elsewhere
                os.mkdir(directory, _PRIVATE_DIR_MODE)
    except (OSError, RuntimeError):
        return None
    return data_dir


def _temp_roots() -> list[str]:
    roots = [tempfile.gettempdir()]
    if os.name == "posix":
        roots.append("/tmp")
    return list(dict.fromkeys(roots))


def _private_etc_dir(mode: str, given: _SandboxFolders) -> Path:
    euid = _effective_uid()
    label = "user" if euid is None else str(euid)
    checked: list[str] = []
    for root in _temp_roots():
        parent = _trusted_directory(root, euid)
        if parent is None or given.holds(parent):
            checked.append(root)
            continue
        usual = parent / f"alysis-code-{label}"
        etc_dir = _claim_private_tree(usual, mode, euid)
        if etc_dir is None:
            etc_dir = _fallback_etc_dir(parent, usual, mode, euid, label)
        if etc_dir is not None and not given.holds(etc_dir):
            return etc_dir
        checked.append(os.fspath(usual))
    data_dir = _alysis_data_dir()
    if data_dir is not None:
        parent = _trusted_directory(data_dir, euid)
        if parent is not None and not given.holds(parent):
            etc_dir = _claim_private_tree(parent / f"alysis-code-{label}", mode, euid)
            if etc_dir is not None and not given.holds(etc_dir):
                return etc_dir
        checked.append(os.fspath(data_dir))
    raise PermissionError(
        "No folder for the Bubblewrap sandbox's /etc files is safe from other users and from "
        f"sandboxed commands (checked {', '.join(checked)}). Set TMPDIR to a folder that only "
        "you or root can change, outside the folders that sandboxed commands are given."
    )


def ensure_minimal_etc_dir(
    *, network: str, sandbox_folders: Iterable[str | os.PathLike[str]]
) -> Path:
    """Write the sandbox's ``/etc`` files and return their folder.

    *sandbox_folders* are the folders the command is given, read-only or
    writable: its project, other granted folders, a server job's folder. The
    files are never kept inside one of them.
    """
    mode = str(network).strip().lower()
    if mode not in _VALID_NETWORK:
        raise ValueError(f"Invalid network mode for minimal /etc: {network!r}")

    root = _private_etc_dir(mode, _SandboxFolders(sandbox_folders))

    uid, gid = _resolve_uid_gid()
    passwd_lines = ["root:x:0:0:root:/tmp/home:/bin/sh"]
    if uid != 0:
        passwd_lines.append(f"user:x:{uid}:{gid}:user:/tmp/home:/bin/sh")
    write_if_changed(root / "passwd", "\n".join(passwd_lines) + "\n")

    group_lines = ["root:x:0:"]
    if gid != 0:
        group_lines.append(f"user:x:{gid}:")
    write_if_changed(root / "group", "\n".join(group_lines) + "\n")

    write_if_changed(
        root / "nsswitch.conf",
        "passwd: files\ngroup: files\nhosts: files dns\n",
    )
    write_if_changed(root / "hosts", "127.0.0.1 localhost\n::1 localhost\n")

    resolv_path = root / "resolv.conf"
    if mode == "on":
        host_resolv = Path("/etc/resolv.conf")
        try:
            if host_resolv.exists():
                write_if_changed(resolv_path, host_resolv.read_text(encoding="utf-8"))
            else:
                write_if_changed(resolv_path, "")
        except OSError:
            write_if_changed(resolv_path, "")
    else:
        write_if_changed(resolv_path, "")

    (root / "ssl" / "certs").mkdir(parents=True, exist_ok=True)
    return root
