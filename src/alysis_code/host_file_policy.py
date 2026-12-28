"""Immutable protected-path policy for model-facing file tools executed by the host.

Capture launcher-owned roots when tools are constructed. Direct file actions hold
native ancestor handles and admit no-follow read handles against these roots; recursive
readers and POSIX final mutations use the contained worker. Existing stale-file checks
and approval decisions remain separate requirements.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import config
from .branding import env_get
from .config import ConfigError
from .host_file_handles import admit_host_path
from .host_runtime_policy import desktop_runtime_roots
from .linked_folders import LeftOut, has_second_name, shapes_a_search, walk_without_links
from .local_memory import memory_home
from .sensitive_paths import in_key_folder
from .tools.errors import ToolError

# Checking comes before the search itself, which has its own time limit.
SEARCH_CHECK_LONGEST_S = 120


class HostFilePolicyError(ToolError):
    denial_code = "host_file_policy_denied"


class SecondPlaceError(HostFilePolicyError):
    """The refusal is about a link or hard link: what is there may belong to another place."""


def _path_names(path: Path) -> tuple[Path, ...]:
    if not path.is_absolute() or "\0" in str(path):
        raise ConfigError("Protected host file paths must be absolute paths.")
    try:
        return tuple(dict.fromkeys((Path(os.path.abspath(path)), path.resolve())))
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError("A protected host file path could not be resolved.") from exc


def _overlaps(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


@dataclass(frozen=True, slots=True)
class HostFilePolicy:
    private_roots: tuple[Path, ...]
    readonly_roots: tuple[Path, ...]

    @classmethod
    def capture(cls, *, readonly_workspace: Path | None = None) -> HostFilePolicy:
        private = [config.config_path().parent, config._data_dir(), memory_home()]
        raw = env_get("ALYSIS_DESKTOP_CONTROL_PATHS")
        if raw is not None:
            try:
                if len(raw) > 131_072:
                    raise ValueError("oversized policy")
                paths = json.loads(raw)
                if (
                    not isinstance(paths, list)
                    or len(paths) > 256
                    or any(
                        not isinstance(path, str)
                        or not path
                        or "\0" in path
                        or not Path(path).is_absolute()
                        for path in paths
                    )
                ):
                    raise ValueError("invalid control paths")
                private.extend(Path(path) for path in paths)
            except (TypeError, ValueError) as exc:
                raise ConfigError("Invalid protected host file policy.") from exc
        readonly = [
            Path(prefix)
            for prefix in (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix)
        ]
        readonly.extend(desktop_runtime_roots())
        readonly.append(Path(__file__).parent)
        if os.name == "nt":
            from .windows_mxc_bundle import runtime_cache_root

            readonly.append(runtime_cache_root())
        if getattr(sys, "frozen", False):
            readonly.append(Path(sys.executable))
        if readonly_workspace is not None:
            readonly.append(readonly_workspace)
        return cls(
            tuple(dict.fromkeys(name for path in private for name in _path_names(path))),
            tuple(dict.fromkeys(name for path in readonly for name in _path_names(path))),
        )

    def _targets(self, root: Path, path: str) -> tuple[Path, ...]:
        try:
            target = root / path
            if os.name == "nt" and any(":" in part for part in target.parts[1:]):
                raise HostFilePolicyError("Blocked access to a Windows alternate data stream.")
            return _path_names(target)
        except ConfigError as exc:
            raise HostFilePolicyError("Blocked access to an unresolved host file path.") from exc

    def guard_write(self, root: Path, path: str) -> None:
        admit_host_path(root / path)
        if any(
            _overlaps(target, protected)
            for target in self._targets(root, path)
            for protected in (*self.private_roots, *self.readonly_roots)
        ):
            raise HostFilePolicyError(f"Blocked write to protected host state or runtime: {path}")
        self.guard_read(root, path)

    def guard_read(self, root: Path, path: str, *, recursive: bool = False) -> None:
        self._guard_read(root, path, recursive=recursive)
        if recursive:
            self._walk(root, path, None)

    def guard_folder(self, root: Path, path: str) -> None:
        """Refuse a folder that is, holds or lies in protected state, without looking inside.

        For access a file tool gets: it checks every file and link itself when it uses one.
        """
        self._guard_read(root, path, recursive=True)

    def guard_search(self, root: Path, path: str, *, one_level: bool = False) -> LeftOut:
        """``guard_read`` for a reader that enters no link and reads no hard-linked file."""
        self._guard_read(root, path, recursive=True)
        left = LeftOut()
        self._walk(root, path, left, one_level=one_level)
        return left

    def _guard_read(self, root: Path, path: str, *, recursive: bool) -> None:
        admit_host_path(root / path)
        targets = self._targets(root, path)
        if any(
            target.is_relative_to(protected) or (recursive and protected.is_relative_to(target))
            for target in targets
            for protected in self.private_roots
        ):
            raise HostFilePolicyError(
                f"Blocked read of private host state: {path}. Choose a narrower ordinary project path."
            )
        # A hardlink can give private state an unrelated name without a symlink to
        # resolve. Reject multiply-linked files before previews/copies return bytes.
        if any(has_second_name(target) for target in targets):
            raise SecondPlaceError(f"Blocked read through a hard-linked file: {path}")

    def _walk(
        self, root: Path, path: str, left: LeftOut | None, *, one_level: bool = False
    ) -> None:
        """Check aliases before a recursive reader starts rather than filtering read secrets.

        Without ``left`` the first link or hard-linked file refuses the read.
        """
        top = root / path
        if os.path.isfile(top):
            return  # Only this one is read, and _guard_read has checked it.
        if not os.path.lexists(top):
            raise HostFilePolicyError(f"Not found: {path}")

        def unreadable(error: OSError) -> None:
            raise HostFilePolicyError("The recursive read scope could not be inspected.") from error

        def linked(directory: Path) -> None:
            if left is None:
                raise SecondPlaceError("Blocked recursive read through a linked directory.")
            left.links.append(directory.relative_to(top).as_posix())

        ends = time.monotonic() + SEARCH_CHECK_LONGEST_S
        for current, folders, files in walk_without_links(top, onerror=unreadable, on_link=linked):
            if left is not None:
                here = Path(current).relative_to(top)
                left.key_folders += [
                    (here / name).as_posix()
                    for name in folders
                    if name != ".git" and in_key_folder(name)  # no reader shows Git's own files
                ]
            for name in files:
                if left is not None and not one_level and time.monotonic() > ends:
                    raise HostFilePolicyError(
                        f"{top} holds too many files to look through in "
                        f"{SEARCH_CHECK_LONGEST_S} seconds. Nothing was searched. Name a folder "
                        'inside it as root_path; fs_list with globs ["*"] shows the files directly '
                        "in a folder at once."
                    )
                file = Path(current) / name
                try:
                    self._guard_read(root, str(file), recursive=False)
                except SecondPlaceError:
                    if left is None or shapes_a_search(file):
                        raise
                    left.second_names.append(file.relative_to(top).as_posix())
            if one_level:
                return

    def guard_opened_read(self, path: Path) -> None:
        """Check the actual no-follow handle name without recursively opening it."""
        if any(
            name.is_relative_to(protected)
            for name in self._targets(path.parent, path.name)
            for protected in self.private_roots
        ):
            raise HostFilePolicyError(
                "Blocked read of private host state through an opened handle."
            )
