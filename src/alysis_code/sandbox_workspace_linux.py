"""Additional Bubblewrap mounts retain real paths and per-workspace protections."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

from .branding import env_get
from .config import ConfigError


def validate_workspace_tree(
    *roots: Path,
    protected: tuple[Path, ...] = (),
    check_preparation: Callable[[], None],
) -> None:
    """Symlinks resolve inside the mount namespace; external hardlinks do not.

    Do not follow symlinks while inspecting. Their destinations must already be
    mounted, so npm's ordinary executable links need no additional authority.
    A hardlinked file is accepted when all its names lie in ``roots``, and all of
    them in or all of them out of the ``protected`` paths: another name could be
    an unapproved host file, or open protected metadata for writing.
    """
    protected_paths = frozenset(map(os.fspath, protected))
    protected_prefixes = tuple(path + os.sep for path in protected_paths)
    outermost: list[Path] = []
    for root in sorted(set(roots), key=lambda path: len(path.parts)):
        if not any(root.is_relative_to(parent) for parent in outermost):
            outermost.append(root)
    pending = list(outermost)
    links: dict[tuple[int, int], tuple[int, list[tuple[str, bool]]]] = {}
    try:
        while pending:
            check_preparation()
            directory = pending.pop()
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise ConfigError("Workspace changed during sandbox alias inspection.")
            with os.scandir(directory) as entries:
                for entry in entries:
                    check_preparation()
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                        path = entry.path
                        is_protected = path in protected_paths or path.startswith(
                            protected_prefixes
                        )
                        links.setdefault((info.st_dev, info.st_ino), (info.st_nlink, []))[1].append(
                            (path, is_protected)
                        )
    except OSError as exc:
        raise ConfigError("Cannot inspect Linux sandbox workspace aliases.") from exc
    for link_count, names in links.values():
        if len(names) != link_count or len({is_protected for _, is_protected in names}) != 1:
            raise ConfigError(
                "The sandbox can't open a project with hardlinked files whose other name is "
                "outside the project or in its protected files, because changing one name changes "
                "both. Replace them with copies: reinstall packages without links to the package "
                "manager's store (pnpm: package-import-method=copy, uv: UV_LINK_MODE=copy), or "
                "clone a local repository with --no-hardlinks. First such file: "
                + min(path for path, _ in names)
            )


def protected_names(
    folder: Path,
    *,
    allow_repo_meta_writes: bool = False,
    creates_repository: bool = False,
    file_tool: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The folders and files below ``folder`` that a command sees read-only, or not at all.

    ``allow_repo_meta_writes``: a Git command that was asked about writes the repository.
    ``creates_repository``: the command makes ``folder``'s ``.git`` where there is none.
    ``file_tool``: the launch is the engine's own worker, which changes the one file a person or
    the approval rules allowed. Instructions and skills are ordinary files for it.
    """
    from .linux_containment import PROGRAM_FOLDERS
    from .skills.discovery import project_skill_root_relative_paths
    from .windows_sandbox import _PROTECTED_DIRS, _PROTECTED_FILES

    git_is_free = allow_repo_meta_writes or (
        creates_repository and not os.path.lexists(folder / ".git")
    )
    if file_tool or allow_repo_meta_writes:
        # Git changes these with the rest when it goes to another branch.
        return tuple(name for name in PROGRAM_FOLDERS if name != ".git" or not git_is_free), ()
    folders = [name for name in _PROTECTED_DIRS if name != ".git" or not git_is_free]
    for parts in project_skill_root_relative_paths():
        if parts[0] not in folders:
            folders.append("/".join(parts))
    return tuple(folders), _PROTECTED_FILES


def add_workspace_bindings(
    args: list[str],
    *,
    root: Path,
    additional: tuple[str, ...],
    read_only: bool,
    profile: str,
    protect_repo_meta: bool,
    clear_env: bool,
    allow_repo_meta_writes: bool = False,
    creates_repository: bool = False,
    file_tool: bool = False,
    runtime_roots: tuple[Path, ...] = (),
    check_preparation: Callable[[], None] = lambda: None,
) -> None:
    if profile != "hardened" or not protect_repo_meta or not clear_env:
        raise ConfigError(
            "Additional Linux/WSL workspace folders require the hardened sandbox policy."
        )
    from .host_file_policy import HostFilePolicy
    from .host_runtime_policy import desktop_runtime_roots
    from .sandbox_runner import _python_runtime_ro_bind_roots

    roots = list(dict.fromkeys([root, *(Path(p) for p in additional)]))
    private = list(HostFilePolicy.capture().private_roots)
    desktop_root = env_get("ALYSIS_DESKTOP_USER_DATA")
    if desktop_root:
        if not Path(desktop_root).is_absolute() or "\0" in desktop_root:
            raise ConfigError("Desktop application data must be an absolute local path.")
        if any(Path(desktop_root).resolve().is_relative_to(path) for path in roots):
            raise ConfigError(
                "A sandbox grant cannot contain the Desktop application's data folder."
            )
    protected_system = [
        Path(p)
        for p in (
            "/usr",
            "/bin",
            "/sbin",
            "/lib",
            "/lib64",
            "/etc",
            "/proc",
            "/sys",
            "/dev",
            "/workspace",
        )
    ]
    protected_system.extend(_python_runtime_ro_bind_roots())
    protected_system.extend(desktop_runtime_roots())
    protected_system.extend(runtime_roots)
    protected_system.append(Path(__file__).parent.resolve())
    for path in roots:
        if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
            raise ConfigError(
                "Additional sandbox folders must be existing canonical absolute directories."
            )
        if path in (Path("/"), Path.home().resolve()) or any(
            part.is_symlink() for part in (path, *path.parents)
        ):
            raise ConfigError(
                "Sandbox folders cannot be filesystem roots, home directories or symbolic links."
            )
        if any(
            path.is_relative_to(p) or p.is_relative_to(path) for p in [*private, *protected_system]
        ):
            raise ConfigError(
                "Additional workspace scope overlaps private state or a trusted runtime."
            )
    protections = []
    for path in roots:
        folders, names = protected_names(
            path,
            allow_repo_meta_writes=allow_repo_meta_writes,
            creates_repository=creates_repository and path == root,
            file_tool=file_tool,
        )
        protections.append((path, [path / name for name in folders], [path / n for n in names]))
    for path, directories, files in protections:
        # Unlike an ordinary symlink resolved by the sandbox, a bind source is
        # resolved by the host. Never import an ungranted metadata alias here.
        for source in (*directories, *files):
            if any(
                candidate.is_symlink()
                for candidate in (source, *source.parents)
                if candidate.is_relative_to(path)
            ):
                raise ConfigError("Protected sandbox metadata cannot contain symlink aliases.")
    if any(
        candidate.is_relative_to(p)
        for candidate in roots
        for _, dirs, files in protections
        for p in [*dirs, *files]
    ):
        raise ConfigError("A workspace cannot be inside another workspace's protected metadata.")
    validate_workspace_tree(
        *roots,
        protected=()
        if read_only
        else tuple(path for _, dirs, files in protections for path in (*dirs, *files)),
        check_preparation=check_preparation,
    )
    # Every granted folder keeps its absolute path, including the primary folder.
    # /workspace remains a compatibility alias and receives the same exclusions.
    for path in sorted(roots, key=lambda p: len(p.parts)):
        args.extend(["--ro-bind" if read_only else "--bind", str(path), str(path)])
    if read_only:
        return
    # Bubblewrap creates an absent mount point in the folder itself and leaves
    # it there; the runners reserve those names first and take them back
    # (linux_containment.program_folders_reserved). For a launch without that, a
    # fresh read-only tmpfs stands in for a missing directory and /dev/null for
    # a missing file. Existing protected sources are never replaced or made writable.
    for path, directories, files in protections:
        destinations = [path]
        if path.is_relative_to(root):
            destinations.append(Path("/workspace") / path.relative_to(root))
        for destination in destinations:
            for source in directories:
                target = destination / source.relative_to(path)
                if source.exists():
                    args.extend(["--ro-bind", str(source), str(target)])
                else:
                    args.extend(["--tmpfs", str(target), "--remount-ro", str(target)])
            for source in files:
                args.extend(
                    [
                        "--ro-bind",
                        str(source) if source.exists() else "/dev/null",
                        str(destination / source.relative_to(path)),
                    ]
                )
