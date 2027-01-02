"""Read-only tool grants use verified installation paths, never PATH discovery.

The Windows known-folder API supplies the installation parent. Project files,
environment overrides and executable search in the working directory cannot
select the executable or enlarge this grant.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import threading
from collections.abc import MutableMapping
from pathlib import Path


def known_folder(csidl: int) -> Path | None:
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.SHGetFolderPathW.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
    ]
    shell.SHGetFolderPathW.restype = ctypes.c_long
    value = ctypes.create_unicode_buffer(32768)
    if shell.SHGetFolderPathW(None, csidl, None, 0, value) != 0:
        return None
    return Path(value.value)


def program_files() -> Path | None:
    return known_folder(0x26)


def _verify_bundled_git_files(root: Path, files: dict[str, str]) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from .windows_sandbox import _local_path

    def verify(relative: str) -> None:
        path = _local_path(root / relative, directory=False)
        with path.open("rb") as binary:
            actual = hashlib.file_digest(binary, "sha256").hexdigest()
        if actual != files[relative]:
            raise ValueError("Bundled Git file integrity check failed: " + relative)

    # The pinned manifest has independent files. Finish all checks before granting the tool.
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(verify, files))


def _open_unwritable(path: Path) -> int | None:
    """Open a file so that nobody can write to it, by any of its names, until it is closed.

    Others may still read, run, rename and delete it, so an update isn't held up. None when
    the computer can't promise this, or while somebody has the file open for writing.
    """
    if os.name != "nt":
        return None
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_READ; share reading and deleting, never writing; existing files, no links.
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x1 | 0x4, None, 3, 0x00200000, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(handle)
        return None


class _CheckedFiles:
    """Files whose content was checked and has been held unwritable ever since."""

    def __init__(self, root: Path, files: dict[str, str]) -> None:
        self.root = root
        self.files = dict(files)
        self._held: dict[str, tuple[int, tuple[int, int]]] = {}

    def check(self) -> bool:
        """Check every file as ``_verify_bundled_git_files`` does; tell whether all are held."""
        from concurrent.futures import ThreadPoolExecutor

        # Held first, then checked: what is read below can't change afterwards. A virus scanner
        # looks at each file when it is first opened, so one after the other can take a minute.
        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                held = list(pool.map(self._hold, self.files))
            if not all(held):
                self.close()
            _verify_bundled_git_files(self.root, self.files)
        except BaseException:
            self.close()
            raise
        return bool(self._held) and self.still_there()

    def _hold(self, relative: str) -> bool:
        descriptor = _open_unwritable(self.root / relative)
        if descriptor is None:
            return False
        try:
            identity = _identity(os.fstat(descriptor))
        except OSError:
            os.close(descriptor)
            return False
        self._held[relative] = (descriptor, identity)
        return True

    def still_there(self) -> bool:
        """Whether each path still leads, without a link, to the file that is held."""
        try:
            for relative, (_descriptor, identity) in self._held.items():
                found = os.lstat(self.root / relative)
                if _is_link(found) or _identity(found) != identity:
                    return False
        except OSError:
            return False
        return True

    def close(self) -> None:
        while self._held:
            os.close(self._held.popitem()[1][0])


def _identity(status: os.stat_result) -> tuple[int, int]:
    return status.st_dev, status.st_ino


def _is_link(status: os.stat_result) -> bool:
    attributes = getattr(status, "st_file_attributes", 0)
    return stat.S_ISLNK(status.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _require_only_pinned_files(root: Path, files: dict[str, str]) -> None:
    """Refuse a file too many, such as a library that Git would load, and any link."""
    actual = set()
    for path in root.rglob("*"):
        status = path.lstat()
        if _is_link(status):
            raise ValueError("Bundled Git contains a link")
        if not stat.S_ISDIR(status.st_mode):
            actual.add(path.relative_to(root).as_posix())
    if actual != set(files) | {"bundle-manifest.json"}:
        raise ValueError("Bundled Git file inventory changed")


_checked_git: _CheckedFiles | None = None
_checked_git_lock = threading.Lock()


def _admit_bundled_git_files(root: Path, files: dict[str, str]) -> None:
    """Refuse the bundled Git unless every file has the pinned content now.

    Reading its many files for every command takes seconds on a slow or busy computer. Files
    that this engine has checked and kept unwritable since can't have other content, so then
    only their places are looked at again: each path must still lead to the held file, with
    no link on the way and nothing beside them. Anything else is read and checked as before.
    """
    global _checked_git
    _require_only_pinned_files(root, files)
    with _checked_git_lock:
        known = _checked_git
        if known is not None:
            if known.root == root and known.files == files and known.still_there():
                return
            _checked_git = None
            known.close()
        checked = _CheckedFiles(root, files)
        if checked.check():
            _checked_git = checked
        else:
            checked.close()


def tool_installation_roots() -> dict[str, Path]:
    """Known installation slots, including absent ones. These paths alone grant no access."""
    parent = program_files()
    if parent is None:
        return {}
    assets = Path(__file__).parent / "assets"
    return {
        "node": parent / "nodejs",
        "git": assets / "windows-git",
        "git-sign": assets / "git-sign",
    }


def installed_tools(*, only: set[str] | None = None) -> dict[str, tuple[Path, Path]]:
    """Admit the selected installations with the same live checks as a shell request."""
    from .windows_sandbox import _local_path

    roots = tool_installation_roots()
    if only is not None:
        roots = {name: root for name, root in roots.items() if name in only}
    result = {}
    node = roots.get("node")
    if node is not None and (node / "node.exe").is_file():
        result["node"] = (_local_path(node / "node.exe", directory=False), _local_path(node))
    bundled = roots.get("git")
    if bundled is not None and bundled.exists():
        root = _local_path(bundled)
        raw = (root / "bundle-manifest.json").read_bytes()
        if (
            hashlib.sha256(raw).hexdigest()
            != "3cb8d24f84c6b2b705aa76457ab7ac931ef1ca3fd66492e1302a159c2f1d094c"
        ):
            raise ValueError("Bundled Git manifest integrity check failed")
        manifest = json.loads(raw)
        _admit_bundled_git_files(root, manifest["files"])
        result["git"] = (root / "cmd/git.exe", root)
    signer_root = roots.get("git-sign")
    if signer_root is not None and signer_root.exists():
        signer = signer_root / "alysis-git-ssh-sign.exe"
        _local_path(signer_root)
        _local_path(signer, directory=False)
        if (
            hashlib.sha256(signer.read_bytes()).hexdigest()
            != "6f0397a21a0d3b31c6972b38c079738b1ba05ae472d19cc4345026ffb6973078"
        ):
            raise ValueError("Contained Git signer integrity check failed")
        result["git-sign"] = (signer, signer_root)
    return result


def search_directories(tools: dict[str, tuple[Path, Path]]) -> list[Path]:
    paths = [binary.parent for binary, _ in tools.values()]
    if "git" in tools:
        root = tools["git"][1]
        paths.extend(
            path
            for path in (root / "ucrt64/bin", root / "mingw64/bin", root / "usr/bin")
            if path.is_dir()
        )
    return list(dict.fromkeys(paths))


def add_bundled_git_to_path(
    environ: MutableMapping[str, str] | None = None, *, windows: bool = os.name == "nt"
) -> Path | None:
    """On Windows without Git, put the engine's own pinned Git last on PATH.

    Restore points (ide/change_ledger.py) and the Git tools run ``git`` from PATH, and
    many Windows computers have no Git: every change was then refused. A Git the person
    installed stays first on PATH, so it is still the one used. Returns the folder added.
    """
    if not windows:
        return None
    environ = os.environ if environ is None else environ
    path = environ.get("PATH", "")
    if shutil.which("git", path=path) is not None:
        return None
    try:
        git = installed_tools().get("git")
    except (OSError, ValueError):  # an altered bundle is never put on PATH
        return None
    if git is None:
        return None
    commands = git[0].parent
    environ["PATH"] = os.pathsep.join(part for part in (path, str(commands)) if part)
    return commands
