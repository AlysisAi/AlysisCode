from __future__ import annotations

import hashlib
import json
import logging
import ntpath
import os
import platform
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Protocol

from .bwrap_etc import ensure_minimal_etc_dir
from .command_text import command_text, use_utf8_console
from .config import AppConfig, ConfigError
from .git_safe import NO_GIT_UPKEEP, names_the_author, with_git_config
from .macos_sandbox import seatbelt_profile
from .process_basics import COMMAND_ENV_DEFAULTS, apply_command_defaults
from .process_reaping import (
    CommandCancelledError,
    CommandCleanupError,
    ProcessGroupRegistry,
    run_in_tracked_process_group,
)
from .project_folders import allowed_roots, containing_root
from .sandbox_settings import (
    ShellSandboxSettings,
    network_leads_out,
    resolve_shell_sandbox_settings,
)

_SENSITIVE_ENV_KEYS = {"ALYSIS_API_KEY", "OPENAI_API_KEY", "ALYSIS_BOTS_TOKEN"}
_LOGGER = logging.getLogger("alysis_code.sandbox_runner")
_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_BWRAP_UNSHARE_CGROUP_SUPPORTED: bool | None = None
_PROTECTED_REPO_META = (".git", ".alysis", ".alysis_images", "alysis-feedback")


def _git_starts_a_named_program(words: list[str]) -> bool:
    """Whether a Git command holds a program to run, or a submodule's place in a Git directory."""
    if words[0] == "submodule" and any(
        word == "foreach" or ".git" in word.casefold().split("/") for word in words
    ):
        return True
    for word in words[1:]:
        name = word[2:].partition("=")[0] if word.startswith("--") else ""
        # Git takes the start of an option's name for the whole.
        if name and any(o.startswith(name) for o in ("exec", "upload-pack", "receive-pack")):
            return True
        if words[0] == "rebase" and re.match(r"-[A-WYZa-z]*x", word):
            return True
    return False


def is_safe_repo_meta_git_command(cmd: str) -> bool:
    """Whether Bubblewrap gives ``cmd`` a Git directory it can write.

    It holds the directory as a whole or not at all (``linux_containment.receives_git_metadata``),
    so every such command is asked about first. True for literal Git commands, also joined by
    ``&&``, ``||`` or ``;``, whose own work is in the repository or its files: a commit, a branch,
    a merge, a stash. Not for one whose work is what a later Git runs (``git config``,
    ``git remote``), a setting given on the command line, Git within another command, or one
    that starts a program it names.
    """
    from .git_native import VERBS
    from .macos_git import literal_git_commands
    from .read_only_commands import is_read_only_command

    commands = literal_git_commands(cmd) or []
    writes = False
    for argv, _ in commands:
        if is_read_only_command(f"git {shlex.join(argv[1:])}", dialect="posix"):
            continue
        words = argv[1:]
        while words[:1] == ["--no-pager"] or (
            words[:1] == ["-c"] and len(words) > 1 and names_the_author(words[1])
        ):
            words = words[2 if words[0] == "-c" else 1 :]
        # The first two make a repository of their own (``macos_git.git_creates_repository``).
        # A worktree can put a branch's files into the folder of hooks.
        if not words or words[0] not in VERBS - {"init", "clone", "worktree"}:
            return False
        if _git_starts_a_named_program(words):
            return False
        writes = True
    return writes


_BWRAP_SYSTEM_BIND_ROOTS = (Path("/usr"), Path("/bin"), Path("/lib"), Path("/lib64"))


class ShellRunner(Protocol):
    # ``cancel_check`` is read while the command runs; once it returns true the
    # command and what it started are stopped and ``CommandCancelledError`` is
    # raised (a Stop, or the run's budget, ends a command that is still running).
    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]: ...


#: What decides which letters a command knows. An app opened from the desktop often has no LANG;
#: Python then sets LC_CTYPE for itself and its commands, so that text is UTF-8. Without it, names
#: in Greek or Chinese come back as codes and a search that ignores case misses them.
_LETTER_SETTINGS = ("LANG", "LC_ALL", "LC_CTYPE")


def _sanitized_env(*, clear_env: bool) -> dict[str, str]:
    # Every shell backend's environment funnels through here, which makes it the
    # one place to declare that nobody is at the keyboard.
    if clear_env:
        env: dict[str, str] = {"HOME": "/tmp/home"}
        env["PATH"] = os.environ.get("PATH") or _DEFAULT_PATH
        env.update({key: os.environ[key] for key in _LETTER_SETTINGS if os.environ.get(key)})
    else:
        blocked = {key.upper() for key in _SENSITIVE_ENV_KEYS}
        env = {k: v for k, v in os.environ.items() if k.upper() not in blocked}
    return with_git_config(apply_command_defaults(env), NO_GIT_UPKEEP)


def _container_env(clear_env: bool, *, allowlist: tuple[str, ...] = ()) -> dict[str, str]:
    if clear_env:
        env: dict[str, str] = {"HOME": "/tmp/home"}
        lang = os.environ.get("LANG")
        if lang:
            env["LANG"] = lang
        return env
    env = _sanitized_env(clear_env=False)
    blocked = {"PATH", "HOME"}
    filtered = {k: v for k, v in env.items() if k.upper() not in blocked}
    if allowlist:
        allowed = {item.upper() for item in allowlist}
        allowed.add("LANG")
        filtered = {k: v for k, v in filtered.items() if k.upper() in allowed}
    filtered["HOME"] = "/tmp/home"
    return filtered


def _workspace_cwd(*, root: Path, cwd: Path) -> str:
    root_abs = root.resolve()
    cwd_abs = cwd.resolve()
    try:
        rel = cwd_abs.relative_to(root_abs)
    except ValueError as e:
        try:
            containing_root(root_abs, cwd_abs)
            return os.fspath(cwd_abs)
        except ValueError:
            raise RuntimeError(f"cwd is outside root: {cwd_abs}") from e
    if not rel.parts:
        return "/workspace"
    return os.fspath(PurePosixPath("/workspace", *rel.parts))


def _protected_repo_paths(root: Path) -> list[tuple[Path, str]]:
    root_abs = root.resolve()
    protected: list[tuple[Path, str]] = []
    for rel in _PROTECTED_REPO_META:
        candidate = root_abs / rel
        if not candidate.exists():
            continue
        # Never follow symlinked metadata roots to avoid binding host paths.
        if candidate.is_symlink():
            continue
        host_path = candidate.resolve()
        try:
            host_path.relative_to(root_abs)
        except ValueError:
            continue
        protected.append((host_path, rel))
    return protected


def _path_is_under_any(path: Path, roots: tuple[Path, ...]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


def _path_is_inside_system_root(path: Path) -> bool:
    return _path_is_under_any(path, _BWRAP_SYSTEM_BIND_ROOTS)


def _path_is_lexically_under_any(path: Path, roots: tuple[Path, ...]) -> bool:
    candidate = path if path.is_absolute() else path.absolute()
    for root in roots:
        root_abs = root if root.is_absolute() else root.absolute()
        try:
            candidate.relative_to(root_abs)
            return True
        except ValueError:
            continue
    return False


def _dedupe_existing_paths(paths: list[Path]) -> tuple[Path, ...]:
    seen: set[str] = set()
    roots: list[Path] = []
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.exists() or _path_is_inside_system_root(resolved):
            continue
        if _path_is_under_any(resolved, tuple(roots)):
            continue
        key = os.fspath(resolved)
        if key in seen:
            continue
        seen.add(key)
        roots.append(resolved)
    return tuple(roots)


def _executable_symlink_parent_roots(executable: Path) -> tuple[Path, ...]:
    roots: list[Path] = []
    seen: set[str] = set()

    def add_root(path: Path) -> None:
        key = os.fspath(path)
        if key in seen:
            return
        seen.add(key)
        roots.append(path)

    def add_symlink_ancestor_parent_roots(path: Path) -> None:
        current = Path(path.anchor or "/")
        for part in path.parts[1:-1]:
            current = current / part
            try:
                is_link = current.is_symlink()
            except OSError:
                continue
            if is_link:
                add_root(current.parent)

    current = executable
    for _ in range(16):
        try:
            if not current.is_symlink():
                break
            target_raw = os.readlink(current)
        except OSError:
            break
        target = Path(target_raw)
        if not target.is_absolute():
            target = current.parent / target
        add_root(target.parent)
        add_symlink_ancestor_parent_roots(target)
        current = target
    return tuple(roots)


def _python_runtime_layout() -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """The folders and files a command is shown of the engine's Python, and their names."""
    from .host_file_policy import HostFilePolicy

    kept_out = (Path.home().resolve(), *HostFilePolicy.capture().private_roots)

    def shared(path: Path) -> bool:
        folder = path.resolve()
        return any(private.is_relative_to(folder) for private in kept_out)

    executable = Path(sys.executable)
    prefixes = tuple(
        dict.fromkeys(
            map(Path, (sys.prefix, sys.exec_prefix, sys.base_prefix, sys.base_exec_prefix))
        )
    )
    shared_prefixes = tuple(prefix.resolve() for prefix in prefixes if shared(prefix))

    def only_python(folder: Path) -> bool:
        return not shared(folder) and not _path_is_under_any(folder, shared_prefixes)

    # An installation is shown whole when its folder is its own. Python can also
    # be installed into a folder that holds the home folder or private state
    # (``~/.local``, for one). Show only its code there: masking the private part
    # instead would expose what other applications keep beside it, and private
    # folders created after the mount.
    names = [executable]
    for prefix in prefixes:
        if shared(prefix):
            names.extend(prefix / part for part in ("lib", sys.platlibdir, "pyvenv.cfg"))
        else:
            names.append(prefix)
    beside = executable.resolve().parent
    candidates = [
        *names[1:],
        beside if only_python(beside) else executable,
        # Editable installs keep engine code outside the interpreter prefix.
        # Bind only the trusted package, not its checkout or neighboring files.
        Path(__file__).resolve().parent,
        # The folder of a link on the way to Python, for what its neighbors lead
        # to. ``_python_runtime_links`` gives the link alone where this does not.
        *filter(only_python, _executable_symlink_parent_roots(executable)),
    ]
    roots = _dedupe_existing_paths(candidates)
    if any(shared(root) for root in roots):
        raise ConfigError(
            "The library folder of the Python that runs Alysis also holds Alysis's private data "
            "or your home folder, so a sandboxed command could read it. Install Alysis in its "
            "own virtual environment, or keep its data elsewhere."
        )
    return roots, tuple(dict.fromkeys(names))


def _python_runtime_ro_bind_roots() -> tuple[Path, ...]:
    return _python_runtime_layout()[0]


def _python_runtime_links(roots: tuple[Path, ...]) -> dict[Path, str]:
    """Links that lead from Python's names to ``roots``, where no mount shows them.

    Each is given again as a link, so the folder it is in stays out of the sandbox
    and the program keeps the name it is started by.
    """
    links: dict[Path, str] = {}
    for name in _python_runtime_layout()[1]:
        place, pending = Path(name.anchor), list(reversed(name.parts[1:]))
        followed = 0
        while pending and followed < 40:  # as many links as Linux follows in one name
            part = pending.pop()
            if part == os.pardir:
                place = place.parent
                continue
            step = place / part
            try:
                target = os.readlink(step) if step.is_symlink() else None
            except OSError:
                break
            if target is None:
                place = step
                continue
            followed += 1
            if not _path_is_lexically_under_any(step, (*_BWRAP_SYSTEM_BIND_ROOTS, *roots)):
                links[step] = target
            leads_to = Path(target)
            if leads_to.is_absolute():
                place = Path(leads_to.anchor)
            pending.extend(reversed(leads_to.parts[1 if leads_to.is_absolute() else 0 :]))
    return links


def _add_bwrap_dir(
    args: list[str],
    dest: PurePosixPath,
    *,
    created_dirs: set[str],
) -> None:
    dest_s = dest.as_posix()
    if dest_s in {"", ".", "/"} or dest.parent == dest or dest_s in created_dirs:
        return
    _add_bwrap_dir(args, dest.parent, created_dirs=created_dirs)
    args.extend(["--dir", dest_s])
    created_dirs.add(dest_s)


def _add_bwrap_ro_bind(
    args: list[str],
    host_path: Path,
    dest_path: Path,
    *,
    created_dirs: set[str],
    bound_dests: set[str],
    resolve_dest: bool = True,
) -> None:
    host_resolved = host_path.resolve()
    if not host_resolved.exists():
        return
    dest = PurePosixPath((dest_path.resolve() if resolve_dest else dest_path.absolute()).as_posix())
    dest_s = dest.as_posix()
    if dest_s in bound_dests:
        return
    _add_bwrap_dir(args, dest.parent, created_dirs=created_dirs)
    args.extend(["--ro-bind", os.fspath(host_resolved), dest_s])
    bound_dests.add(dest_s)


def _add_python_runtime_bindings(
    args: list[str], *, created_dirs: set[str]
) -> tuple[tuple[Path, ...], dict[Path, str]]:
    """Show the engine's Python; return what was mounted and the links added for it."""
    bound_dests: set[str] = set()
    roots = _python_runtime_ro_bind_roots()
    for root in roots:
        _add_bwrap_ro_bind(
            args,
            root,
            root,
            created_dirs=created_dirs,
            bound_dests=bound_dests,
        )
    links = _python_runtime_links(roots)
    for link, target in links.items():
        _add_bwrap_dir(args, PurePosixPath(link.parent.as_posix()), created_dirs=created_dirs)
        args.extend(["--symlink", target, link.as_posix()])
    return roots, links


class _RuntimeScopeRefused(ConfigError):
    """A runtime folder's own contents keep it from being shown to a command."""


def _add_host_runtime_bindings(
    args: list[str],
    *,
    path_value: str | None,
    workspace_roots: tuple[Path, ...],
    python_roots: tuple[Path, ...],
    python_links: Mapping[Path, str],
    created_dirs: set[str],
    check_preparation: Callable[[], None],
) -> tuple[Path, ...]:
    """Use the same executable discovery as Seatbelt, plus explicit runtime data."""
    from .host_file_policy import HostFilePolicy
    from .host_runtime_policy import desktop_runtime_roots
    from .posix_runtime_paths import below_any, path_runtime_paths

    policy = HostFilePolicy.capture()
    home = Path.home().resolve()
    bound_dests: set[str] = set()
    mounted_directories: set[Path] = set()
    available_roots = (*_BWRAP_SYSTEM_BIND_ROOTS, *python_roots)
    discovered = path_runtime_paths(
        path_value,
        workspace_roots=workspace_roots,
        system_paths=available_roots,
        check_preparation=check_preparation,
    )
    requested = desktop_runtime_roots()
    admitted: list[Path] = []
    inspected_roots: set[Path] = set()
    left_out: set[Path] = set()
    in_private, in_workspace = below_any(policy.private_roots), below_any(workspace_roots)
    in_available = below_any(available_roots)
    holds_private = {p for private in policy.private_roots for p in (private, *private.parents)}
    holds_workspace = {p for folder in workspace_roots for p in (folder, *folder.parents)}
    home_and_above = {home, *home.parents}
    for path in dict.fromkeys((*requested, *discovered)):
        check_preparation()
        root = path.resolve()
        holds_home = root in home_and_above
        if holds_home or root in holds_private or in_private(root):
            # Discovery only infers that a folder beside a program is its code.
            # One that holds the home folder or private state is a shared data
            # folder: leave all of it out, its other contents included, and
            # keep the command. Masking the private part instead would expose
            # those contents, and private folders created after the mount.
            if path not in requested:
                continue
            if holds_home:
                raise ConfigError("Runtime access requires a narrow installation directory.")
            raise ConfigError("A sandbox runtime scope cannot overlap private host state.")
        if root in holds_workspace or in_workspace(root):
            raise ConfigError("A sandbox workspace cannot overlap a trusted runtime.")
        if root in left_out:
            continue
        # A hardlink can expose an unapproved file under a runtime's otherwise
        # ordinary name. Do not follow symlinks: their targets still need their
        # own namespace mount. Trusted runtime trees must use copied files.
        pending = []
        inspected = 0
        already_available = in_available(root)
        try:
            if not already_available and root.exists() and root not in inspected_roots:
                info = root.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                    raise _RuntimeScopeRefused("Runtime executable is hardlinked to another file.")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(root)
                inspected_roots.add(root)
            while pending:
                check_preparation()
                directory = pending.pop()
                if not stat.S_ISDIR(directory.lstat().st_mode):
                    raise ConfigError("Runtime directory changed during sandbox preparation.")
                with os.scandir(directory) as entries:
                    for entry in entries:
                        check_preparation()
                        inspected += 1
                        if inspected > 200_000:
                            raise _RuntimeScopeRefused(
                                "Runtime scope is too large; choose a narrower installation."
                            )
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(Path(entry.path))
                        elif stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                            raise _RuntimeScopeRefused(
                                "Runtime scope contains hardlinked files; install with copy semantics."
                            )
        except _RuntimeScopeRefused:
            # Installers often link a program's files to their own cache or store.
            # Found only through PATH, such a program is left out, like the shared
            # folders above: it must not end every command that never runs it.
            if path in requested:
                raise
            left_out.add(root)
            continue
        except OSError as exc:
            raise ConfigError("Cannot inspect the sandbox runtime scope.") from exc
        admitted.append(root)
        if any(link in path.parents for link in python_links):
            # A link given for Python leads there too, so the folder it names
            # cannot be made again. Show the program where that link leads.
            path = path.parent.resolve() / path.name
        if path in python_links or not mounted_directories.isdisjoint((path, *path.parents)):
            continue
        if path != root:
            if _path_is_lexically_under_any(path, available_roots):
                continue
            # Preserve executable identity and self-relative library lookup.
            # Mounting the target file at its alias would turn the symlink into
            # a different executable path (for example Node's process.execPath).
            _add_bwrap_dir(args, PurePosixPath(path.parent), created_dirs=created_dirs)
            args.extend(["--symlink", str(root), str(path)])
            bound_dests.add(str(path))
            continue
        if already_available:
            continue
        _add_bwrap_ro_bind(
            args,
            root,
            path,
            created_dirs=created_dirs,
            bound_dests=bound_dests,
            resolve_dest=False,
        )
        if root.is_dir():
            mounted_directories.add(path)
    return tuple(dict.fromkeys(admitted))


def _hardened_java_config_ro_bind_paths(*, etc_root: Path = Path("/etc")) -> tuple[Path, ...]:
    paths: list[Path] = []
    seen: set[str] = set()
    try:
        candidates = [*etc_root.glob("java-*"), etc_root / ".java"]
    except OSError:
        candidates = [etc_root / ".java"]
    for candidate in sorted(candidates, key=os.fspath):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.exists() or not resolved.is_dir():
            continue
        resolved_key = os.fspath(resolved)
        if resolved_key in seen:
            continue
        seen.add(resolved_key)
        paths.append(candidate)
    return tuple(paths)


def _add_hardened_java_config_bindings(args: list[str]) -> None:
    for path in _hardened_java_config_ro_bind_paths():
        # bwrap consumes Linux namespace paths even when this pure argv builder
        # is exercised by the Windows test harness.
        path_s = path.as_posix()
        args.extend(["--ro-bind", path_s, path_s])


def _bwrap_path_value(path_value: str | None) -> str:
    entries: list[str] = []
    for raw in (path_value or _DEFAULT_PATH).split(os.pathsep):
        cleaned = raw.strip()
        if cleaned and cleaned not in entries:
            entries.append(cleaned)
    return os.pathsep.join(entries)


def _host_verification_launcher_unavailable(command: str, cwd: Path) -> bool:
    """Observe a missing direct verifier executable before the host shell runs."""
    from .verification_command_analysis import analyze_verification_command

    if os.name != "posix" or os.environ.get("BASH_ENV") or os.environ.get("ENV"):
        return False
    analysis = analyze_verification_command(command, trusted=True, workspace_root=cwd)
    # Wrappers, assignments and shell functions need their own environment;
    # a host PATH lookup cannot establish whether those launched a checker.
    if not (
        analysis.is_valid_verifier
        and analysis.parts
        and analysis.shell_control_flow == "none"
        and analysis.unwrapped_command == analysis.normalized_command
        and not any(key.startswith("BASH_FUNC_") for key in os.environ)
    ):
        return False
    head = shlex.split(command)[0]
    if head == "command" or any(character in head for character in "$~*?[]=\\"):
        return False
    search_path = os.pathsep.join(
        str(cwd / part) if not Path(part).is_absolute() else part for part in os.get_exec_path()
    )
    executable = str(cwd / head) if "/" in head and not Path(head).is_absolute() else head
    return shutil.which(executable, path=search_path) is None


def _host_shell_is_cmd() -> bool:
    """Whether Windows' cmd.exe is what runs a host command (``shell=True``)."""
    shell = ntpath.basename(os.environ.get("COMSPEC") or "cmd.exe").lower()
    return platform.system() == "Windows" and shell == "cmd.exe"


def whole_host_command(cmd: str) -> str:
    """``cmd`` as the host's shell runs all of it; refused when it would run only a part.

    cmd.exe takes a command up to its first line break. It leaves the other lines out without
    a word, and reports what the first one gave as the result of the command.
    """
    if not _host_shell_is_cmd():
        return cmd
    lines = [line for line in cmd.split("\n") if line.strip()]
    if len(lines) > 1:
        raise ConfigError(
            "Nothing was started: cmd.exe runs only the first line of a command, and this one has "
            "several. Put the steps on one line with && or &, or save them as a script file "
            "and run that."
        )
    return lines[0].rstrip("\r") if lines else cmd


@dataclass(frozen=True)
class HostShellRunner:
    additional_workspace_roots: tuple[str, ...] = ()
    process_group_registry: ProcessGroupRegistry | None = None
    close_stdin: bool = False
    # True when this runner stands in for a sandbox that is not available here: the shell
    # guards then ask the user to approve each command (see select_shell_sandbox_backend).
    requires_command_approval: bool = False

    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = whole_host_command(cmd)
        launcher_unavailable = _host_verification_launcher_unavailable(cmd, cwd)
        use_utf8_console()
        result = run_in_tracked_process_group(
            cmd,
            shell=True,
            cwd=str(cwd),
            timeout=timeout_s,
            registry=self.process_group_registry,
            origin="shell_run:host",
            command_label=cmd,
            env=apply_command_defaults(dict(os.environ)),
            stdin=subprocess.DEVNULL if self.close_stdin else None,
            cancel_check=cancel_check,
        )

        if launcher_unavailable and result.returncode == 127:
            result.host_launcher_unavailable = True
        return result


@dataclass(frozen=True)
class DisabledShellRunner:
    reason: str = "Shell execution is disabled."

    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        raise RuntimeError(self.reason)


class LazyShellRunner:
    def __init__(
        self,
        loader: Callable[[], ShellRunner],
        *,
        settings: ShellSandboxSettings | None = None,
    ) -> None:
        self._loader = loader
        self._runner: ShellRunner | None = None
        self._load_error: Exception | None = None
        self._settings = settings

    @property
    def execution_settings(self) -> ShellSandboxSettings | None:
        """Settings captured by the loader, unaffected by later config edits."""
        return self._settings

    @property
    def resolved_runner(self) -> ShellRunner | None:
        """Inspect an already-loaded runner without initializing a helper."""
        return self._runner

    def _resolve_runner(self) -> ShellRunner:
        if self._runner is not None:
            return self._runner
        if self._load_error is not None:
            raise self._load_error
        try:
            runner = self._loader()
        except Exception as exc:
            self._load_error = exc
            raise
        self._runner = runner
        return runner

    @property
    def requires_command_approval(self) -> bool:
        try:
            runner = self._resolve_runner()
        except Exception:  # noqa: BLE001 - the same error is raised when a command runs
            return False
        return bool(getattr(runner, "requires_command_approval", False))

    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        runner = self._resolve_runner()
        if cancel_check is None:
            return runner.run(root=root, cwd=cwd, cmd=cmd, timeout_s=timeout_s)
        return runner.run(
            root=root, cwd=cwd, cmd=cmd, timeout_s=timeout_s, cancel_check=cancel_check
        )


def _validate_bwrap_primary_host_scope(root: Path, *, filesystem_access: str) -> None:
    """The primary /workspace alias must preserve the host file-tool boundary."""
    from .branding import env_get
    from .host_file_policy import HostFilePolicy

    policy = HostFilePolicy.capture()
    if any(
        root.is_relative_to(private) or private.is_relative_to(root)
        for private in policy.private_roots
    ):
        raise ConfigError("The primary sandbox workspace overlaps private host state.")
    desktop_root = env_get("ALYSIS_DESKTOP_USER_DATA")
    if desktop_root:
        desktop = Path(desktop_root)
        if not desktop.is_absolute() or "\0" in desktop_root:
            raise ConfigError("Desktop application data must be an absolute local path.")
        if desktop.resolve().is_relative_to(root):
            raise ConfigError(
                "A sandbox grant cannot contain the Desktop application's data folder."
            )
    if filesystem_access == "workspace-write" and any(
        root.is_relative_to(runtime) or runtime.is_relative_to(root)
        for runtime in (*policy.readonly_roots, Path(__file__).parent.resolve())
    ):
        # A read-only mount at the runtime's original name leaves the /workspace
        # alias writable. Refuse overlapping writes rather than rely on pathname
        # checks before a concurrently mutable worker operation.
        raise ConfigError("The primary sandbox workspace overlaps a trusted runtime.")


def _held_names_for_git(cwd: Path, cmd: str) -> str:
    """An ignore pattern for the repository's ``.alysis``, which Git can't change here.

    With it in view ``git stash -u`` and ``git clean -d`` stop halfway. Other commands see one
    that has something in it, so that it can be committed.
    """
    from .macos_git import literal_git_commands

    clears = any({"stash", "clean"} & {*argv} for argv, _ in literal_git_commands(cmd) or [])
    for folder in (cwd, *cwd.parents):
        if os.path.lexists(folder / ".git"):
            try:
                hidden = clears or not os.listdir(folder / ".alysis")
            except OSError as exc:
                hidden = isinstance(exc, FileNotFoundError)
            return "/.alysis/\n" if hidden else ""
    return ""


def _git_preferences(
    etc_dir: Path, project: Path, held: str, writable: Iterable[Path] = ()
) -> list[str]:
    """Arguments that give Git in the sandbox the person's name and the like, and ``held``.

    Without the name a commit fails there, or gets one that the model made up. The files are
    the system's: the project's own settings and those a command makes in its HOME count first.
    """
    from .bwrap_etc import write_if_changed
    from .macos_git import global_preferences

    git = shutil.which("git", path=_DEFAULT_PATH)
    if git is None:
        return []
    config = ignored = b""
    with suppress(ConfigError):  # Git says itself what is wrong, or that there is no name.
        config, ignored = global_preferences(project, git=git, writable=writable)
    files = {"gitconfig": config, "gitignore": ignored + held.encode()}
    if files["gitignore"]:
        files["gitconfig"] += b"[core]\n\texcludesFile = /etc/gitignore\n"
    args: list[str] = []
    for name, content in files.items():
        if content:
            # Commands that run at once in other projects can have others.
            path = etc_dir / f"{name}-{hashlib.sha256(content).hexdigest()[:16]}"
            write_if_changed(path, content)
            args.extend(["--ro-bind", os.fspath(path), f"/etc/{name}"])
    return [*args, "--setenv", "GIT_CONFIG_SYSTEM", "/etc/gitconfig"] if args else []


def _build_bwrap_argv(
    *,
    root: Path,
    cwd: Path,
    cmd: str,
    network: str,
    clear_env: bool,
    profile: str,
    unshare_cgroup: bool,
    protect_repo_meta: bool = True,
    allow_repo_meta_writes: bool = False,
    creates_repository: bool = False,
    file_tool: bool = False,
    filesystem_access: str = "workspace-write",
    additional_workspace_roots: tuple[str, ...] = (),
    check_preparation: Callable[[], None] | None = None,
    system_path_only: bool = False,
    confinement: tuple[int | None, int] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Build bwrap argv + parent-process env without starting subprocesses.

    ``confinement`` holds the descriptors of the system call filter, for a command
    in a closed scope (``bwrap_scope_is_closed``), and of the report about the sandbox.
    """

    if check_preparation is None:
        deadline = time.monotonic() + 30

        def check_preparation() -> None:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(
                    cmd, 30, stderr="Sandbox preparation timed out before launch."
                )

    check_preparation()

    root_abs = root.resolve()
    additional_workspace_roots = tuple(
        dict.fromkeys((*additional_workspace_roots, *map(os.fspath, allowed_roots(root)[1:])))
    )
    _validate_filesystem_access(filesystem_access)
    # This applies even without additional roots or a Desktop launcher. Otherwise
    # a contained file worker can follow a post-admission alias into private state
    # already present beneath the primary mount.
    _validate_bwrap_primary_host_scope(root_abs, filesystem_access=filesystem_access)
    workdir = (
        _workspace_cwd(root=root_abs, cwd=cwd)
        if cwd.resolve().is_relative_to(root_abs)
        else os.fspath(cwd.resolve())
    )
    from .sandbox_workspace import contains_workspace_path

    if not contains_workspace_path(root_abs, cwd, additional_workspace_roots):
        raise ConfigError("cwd is outside root and approved additional sandbox workspaces")
    run_env = _sanitized_env(clear_env=clear_env)
    # The fixed Python file operations use an absolute interpreter and its explicit
    # runtime mounts. Discovering executables on the user's PATH can exhaust their
    # deadline, especially when WSL has imported Windows installation directories.
    path_value = _bwrap_path_value(os.defpath if system_path_only else run_env.get("PATH"))
    args: list[str] = ["bwrap", "--die-with-parent"]
    created_dirs: set[str] = set()
    if clear_env:
        args.append("--clearenv")
    if profile == "hardened":
        args.extend(["--unshare-pid", "--unshare-ipc", "--unshare-uts"])
        if unshare_cgroup:
            args.append("--unshare-cgroup")
    else:
        args.append("--unshare-pid")

    workspace_bind = "--ro-bind" if filesystem_access == "read-only" else "--bind"
    args.extend([workspace_bind, os.fspath(root_abs), "/workspace"])
    # Repo-meta protection now honors the protect_repo_meta setting (it was
    # previously welded to the hardened profile, making the config knob dead on
    # the bwrap backend), and a vetted safe git write skips the read-only
    # mounts for its single invocation.
    protected_paths = (
        [
            (path, name)
            for path, name in _protected_repo_paths(root_abs)
            if name != ".git" or not allow_repo_meta_writes
        ]
        if profile == "hardened" and protect_repo_meta
        else []
    )
    for host_path, rel_posix_path in protected_paths:
        args.extend(
            [
                "--ro-bind",
                os.fspath(host_path),
                f"/workspace/{rel_posix_path}",
            ]
        )
    if profile == "hardened":
        for sys_dir in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(sys_dir).exists():
                args.extend(["--ro-bind", sys_dir, sys_dir])
        # Bubblewrap mounts these files by name. Inside a granted folder, this
        # or another command could replace one with a link to any host file.
        etc_dir = ensure_minimal_etc_dir(
            network=network, sandbox_folders=(root_abs, *additional_workspace_roots)
        )
        args.extend(
            [
                "--dir",
                "/etc",
                "--ro-bind",
                os.fspath(etc_dir / "passwd"),
                "/etc/passwd",
                "--ro-bind",
                os.fspath(etc_dir / "group"),
                "/etc/group",
                "--ro-bind",
                os.fspath(etc_dir / "nsswitch.conf"),
                "/etc/nsswitch.conf",
                "--ro-bind",
                os.fspath(etc_dir / "hosts"),
                "/etc/hosts",
                "--ro-bind",
                os.fspath(etc_dir / "resolv.conf"),
                "/etc/resolv.conf",
            ]
        )
        if Path("/etc/alternatives").exists():
            args.extend(["--ro-bind", "/etc/alternatives", "/etc/alternatives"])
        if not system_path_only:
            held = _held_names_for_git(cwd.resolve(), cmd) if protect_repo_meta else ""
            writable = (root_abs, *map(Path, additional_workspace_roots))
            args.extend(_git_preferences(etc_dir, cwd.resolve(), held, writable))
        _add_hardened_java_config_bindings(args)
        _add_hardened_tls_bindings(args)
    else:
        for sys_dir in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
            if Path(sys_dir).exists():
                args.extend(["--ro-bind", sys_dir, sys_dir])

    args.extend(
        [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--dir",
            "/tmp/home",
        ]
    )
    created_dirs.update({"/proc", "/dev", "/tmp", "/tmp/home"})
    if not system_path_only:
        from .linux_containment import root_limits

        # The fixed file operations keep root's rights to the project's files.
        # They are not commands: the engine chooses the program they run.
        args.extend(root_limits())
    python_roots, python_links = _add_python_runtime_bindings(args, created_dirs=created_dirs)
    runtime_roots = _add_host_runtime_bindings(
        args,
        path_value=path_value,
        workspace_roots=(root_abs, *(Path(p) for p in additional_workspace_roots)),
        python_roots=python_roots,
        python_links=python_links,
        created_dirs=created_dirs,
        check_preparation=check_preparation,
    )
    from .host_runtime_policy import desktop_runtime_roots

    if additional_workspace_roots or desktop_runtime_roots():
        from .sandbox_workspace_linux import add_workspace_bindings

        add_workspace_bindings(
            args,
            root=root_abs,
            additional=additional_workspace_roots,
            read_only=filesystem_access == "read-only",
            profile=profile,
            protect_repo_meta=protect_repo_meta,
            clear_env=clear_env,
            allow_repo_meta_writes=allow_repo_meta_writes,
            creates_repository=creates_repository,
            file_tool=file_tool,
            runtime_roots=runtime_roots,
            check_preparation=check_preparation,
        )
    else:
        from .sandbox_workspace_linux import validate_workspace_tree

        validate_workspace_tree(
            root_abs,
            protected=()
            if filesystem_access == "read-only"
            else tuple(path for path, _ in protected_paths),
            check_preparation=check_preparation,
        )
        args.extend(_link_at_own_path(args, root_abs))

    command_filter, report = confinement or (None, None)
    if command_filter is not None:
        from .linux_containment import outside_channels

        for channel in outside_channels(
            (*python_roots, *runtime_roots),
            system_roots=_BWRAP_SYSTEM_BIND_ROOTS,
            check_preparation=check_preparation,
        ):
            args.extend(["--ro-bind", "/dev/null", os.fspath(channel)])
        args.extend(["--seccomp", str(command_filter)])
    if report is not None:
        args.extend(["--info-fd", str(report)])
    args.extend(
        [
            "--chdir",
            workdir,
            "--setenv",
            "HOME",
            "/tmp/home",
        ]
    )
    if path_value:
        args.extend(["--setenv", "PATH", path_value])
    for name in (*_LETTER_SETTINGS, *COMMAND_ENV_DEFAULTS):
        if value := run_env.get(name):
            args.extend(["--setenv", name, value])
    if clear_env:
        for key, value in with_git_config({}, NO_GIT_UPKEEP).items():
            args.extend(["--setenv", key, value])
    if network == "off":
        args.append("--unshare-net")
    args.extend(["sh", "-lc", cmd])
    check_preparation()
    return args, run_env


def _preparation_check(
    cmd: str, timeout_s: float, deadline: float, cancel_check: Callable[[], bool] | None
) -> Callable[[], None]:
    """What a runner asks between the steps before it launches ``cmd``."""

    def check_preparation() -> None:
        if cancel_check is not None and cancel_check():
            raise CommandCancelledError(cmd)
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(
                cmd, timeout_s, stderr="Sandbox preparation timed out before launch."
            )

    return check_preparation


@lru_cache(maxsize=4)
def bubblewrap_is_refused(program: str) -> bool:
    """Whether Bubblewrap itself says that it can make no sandbox here. Unknown counts as no."""
    try:
        done = subprocess.run(
            [program, "--ro-bind", "/", "/", "true"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode != 0 and done.stderr.startswith(b"bwrap: ")


def _link_at_own_path(args: list[str], root: Path) -> list[str]:
    """The project under its own path too: people and models name it so in commands.

    A link to /workspace opens nothing new and keeps every protection there. None where a
    folder of the sandbox lies around the project or inside it: the link could not be made.
    """
    places = {"--ro-bind": 2, "--bind": 2, "--symlink": 2, "--tmpfs": 1, "--dir": 1}
    for index, kind in enumerate(args):
        if kind not in places:
            continue
        place = Path(args[index + places[kind]])
        around = root.is_relative_to(place) and kind not in ("--tmpfs", "--dir")
        if around or place.is_relative_to(root):
            return []
    return ["--symlink", "/workspace", os.fspath(root)]


def host_name(name: str | PurePosixPath, root: Path) -> Path:
    """What a path that a Bubblewrap sandbox names is called outside: ``root`` is /workspace there."""
    inside = PurePosixPath(name)
    if inside.is_relative_to("/workspace"):
        return root / inside.relative_to("/workspace")
    return Path(inside)


def _bwrap_readonly_paths(args: list[str], root: Path) -> tuple[Path, ...]:
    """What a Bubblewrap launch mounts read-only, by its host name: ``root`` is at /workspace."""
    names = [
        PurePosixPath(args[index + offset])
        for index, option in enumerate(args)
        for offset in ((2,) if option == "--ro-bind" else (1,) if option == "--remount-ro" else ())
    ]
    return tuple(host_name(name, root) for name in names)


@dataclass(frozen=True)
class BwrapShellRunner:
    network: str = "off"
    clear_env: bool = True
    profile: str = "hardened"
    protect_repo_meta: bool = True
    safe_git_writes: bool = True
    process_group_registry: ProcessGroupRegistry | None = None
    close_stdin: bool = False
    filesystem_access: str = "workspace-write"
    additional_workspace_roots: tuple[str, ...] = ()

    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
        system_path_only: bool = False,
        file_tool: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        from .macos_git import git_creates_repository

        deadline = time.monotonic() + timeout_s
        check_preparation = _preparation_check(cmd, timeout_s, deadline, cancel_check)
        with ExitStack() as lifetime:
            confinement = None
            # A subclass runs for a controller of its own, with its own rules
            # about what a command may create. It was not measured with these.
            if type(self) is BwrapShellRunner:
                confinement = lifetime.enter_context(
                    bwrap_confinement(
                        root,
                        cmd,
                        closed=not system_path_only
                        and bwrap_scope_is_closed(
                            network=self.network,
                            clear_env=self.clear_env,
                            protect_repo_meta=self.protect_repo_meta,
                            profile=self.profile,
                        ),
                        additional_workspace_roots=self.additional_workspace_roots,
                        filesystem_access=self.filesystem_access,
                        allow_repo_meta_writes=self._writes_repo_meta(cmd),
                        creates_repository=git_creates_repository(cmd),
                        file_tool=file_tool,
                        check_preparation=check_preparation,
                    )
                )
            args, run_env = self._launch(
                root=root,
                cwd=cwd,
                cmd=cmd,
                check_preparation=check_preparation,
                system_path_only=system_path_only,
                file_tool=file_tool,
                confinement=confinement.launch if confinement is not None else None,
            )
            return run_in_tracked_process_group(
                args,
                cwd=os.fspath(root.resolve()),
                env=run_env,
                timeout=max(0, deadline - time.monotonic()),
                registry=self.process_group_registry,
                origin="shell_run:bwrap",
                command_label=cmd,
                stdin=subprocess.DEVNULL if self.close_stdin else None,
                cancel_check=cancel_check,
                **({"pass_fds": confinement.inherited} if confinement is not None else {}),
            )

    def run_in_host_sandbox(
        self,
        *,
        root: Path,
        argv: list[str],
        changes: tuple[str, ...],
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the Engine's own fixed file worker where the host's sandbox holds the whole Engine
        (host_sandbox_holds_engine) and Bubblewrap can't start a second one.

        Never for a command somebody wrote. The worker gets a Bubblewrap launch's checks of the
        folders and its clean environment, and holds itself to what that launch would show it
        (file_worker_confinement). ``changes``, the paths it is to change, may not be in a place
        that launch mounts read-only. No confined command runs beside it that could swap a path
        after these checks: none can start here.
        """
        from .file_worker_confinement import confined_worker_environment

        deadline = time.monotonic() + timeout_s
        label = shlex.join(argv)
        mounts, run_env = self._launch(
            root=root,
            cwd=root,
            cmd=label,
            check_preparation=_preparation_check(label, timeout_s, deadline, cancel_check),
            # Git and ripgrep come from the system's own folders (confined_worker_environment).
            system_path_only=True,
            file_tool=True,
        )
        resolved = root.resolve()
        readonly = _bwrap_readonly_paths(mounts, resolved)
        for change in changes:
            target = resolved / change
            if any(
                name.is_relative_to(place)
                for name in (Path(os.path.abspath(target)), target.resolve())
                for place in readonly
            ):
                raise ConfigError(f"This place can't be changed here: {change}")
        run_env.update(confined_worker_environment(mounts))
        return run_in_tracked_process_group(
            argv,
            cwd=os.fspath(resolved),
            env=run_env,
            timeout=max(0, deadline - time.monotonic()),
            registry=self.process_group_registry,
            origin="file_worker:host_sandbox",
            command_label=label,
            stdin=subprocess.DEVNULL,
            cancel_check=cancel_check,
            # What the worker started ends with it, as in a Bubblewrap launch.
            track_descendants=True,
        )

    def _writes_repo_meta(self, cmd: str) -> bool:
        return bool(
            self.protect_repo_meta and self.safe_git_writes and is_safe_repo_meta_git_command(cmd)
        )

    def _launch(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        check_preparation: Callable[[], None],
        system_path_only: bool,
        file_tool: bool = False,
        confinement: tuple[int | None, int] | None = None,
    ) -> tuple[list[str], dict[str, str]]:
        """The arguments and environment of one Bubblewrap launch, its folders checked."""
        from .macos_git import git_creates_repository

        return _build_bwrap_argv(
            root=root,
            cwd=cwd,
            cmd=cmd,
            network=self.network,
            clear_env=self.clear_env,
            profile=self.profile,
            unshare_cgroup=_supports_bwrap_unshare_cgroup(),
            protect_repo_meta=self.protect_repo_meta,
            allow_repo_meta_writes=self._writes_repo_meta(cmd),
            creates_repository=git_creates_repository(cmd),
            file_tool=file_tool,
            filesystem_access=self.filesystem_access,
            additional_workspace_roots=self.additional_workspace_roots,
            check_preparation=check_preparation,
            system_path_only=system_path_only,
            confinement=confinement,
        )


def bwrap_scope_is_closed(
    *, network: str, clear_env: bool, protect_repo_meta: bool, profile: str
) -> bool:
    """Whether Bubblewrap also closes what Linux namespaces leave open for this scope.

    The shell's launches ask this: foreground and background, whoever runs
    them. Whether a command may skip the person is another question
    with more conditions (``linux_scope_has_no_remote_route``).
    """
    from .host_browser import is_wsl
    from .linux_containment import command_filter

    return bool(
        not network_leads_out(network)
        and clear_env
        and protect_repo_meta
        and profile == "hardened"
        and not is_wsl()
        and command_filter() is not None
    )


@dataclass
class BwrapConfinement:
    """The limits of one launch and the names reserved for it, held until its sandbox is gone.

    ``launch`` is the filter bwrap reads, in a closed scope, and the report it writes.
    """

    launch: tuple[int | None, int]
    report: int
    reserved: tuple[tuple[Path, int], ...]
    handed_over: bool = False  # another process holds them now and gives them back

    @property
    def inherited(self) -> tuple[int, ...]:
        return tuple(descriptor for descriptor in self.launch if descriptor is not None)


@contextmanager
def bwrap_confinement(
    root: Path,
    cmd: str,
    *,
    closed: bool,
    additional_workspace_roots: tuple[str, ...] = (),
    filesystem_access: str,
    allow_repo_meta_writes: bool = False,
    creates_repository: bool = False,
    file_tool: bool = False,
    check_preparation: Callable[[], None],
) -> Iterator[BwrapConfinement | None]:
    """Prepare the limits of one command and reserve the names it must not create.

    None where there is nothing to limit or to reserve.
    """
    from .bubblewrap_owner import sandbox_ended
    from .host_runtime_policy import desktop_runtime_roots
    from .linux_containment import command_filter, filter_descriptor, program_folders_reserved
    from .sandbox_workspace_linux import protected_names

    def mount_points(folder: Path) -> tuple[str, ...]:
        folders, files = protected_names(
            folder,
            allow_repo_meta_writes=allow_repo_meta_writes,
            creates_repository=creates_repository and folder == root.resolve(),
            file_tool=file_tool,
        )
        return (*folders, *files) if mounts else ()

    mounts = bool(additional_workspace_roots or allowed_roots(root)[1:] or desktop_runtime_roots())
    if not closed and (filesystem_access == "read-only" or not mounts):
        yield None
        return
    program = command_filter() if closed else None
    if closed and program is None:
        raise ConfigError("This command needs a system call filter that is not available here.")
    report, reported = os.pipe()
    with ExitStack() as lifetime:
        lifetime.callback(os.close, report)
        # bwrap writes to its own copy. The report ends only when this one is
        # closed too, which has to happen before the reservation asks for it.
        written = lifetime.enter_context(os.fdopen(reported, "wb", buffering=0))
        confinement: BwrapConfinement | None = None
        roots = (*allowed_roots(root), *additional_workspace_roots)
        reserved = lifetime.enter_context(
            program_folders_reserved(
                roots if filesystem_access != "read-only" else (),
                names=_reserved_names(cmd) if closed else (),
                mount_points=mount_points,
                ended=lambda: (
                    not (confinement is not None and confinement.handed_over)
                    and sandbox_ended(report)
                ),
                check_preparation=check_preparation,
            )
        )
        lifetime.callback(written.close)
        filtered = lifetime.enter_context(filter_descriptor(program)) if program else None
        launch = (filtered, reported)
        confinement = BwrapConfinement(launch=launch, report=report, reserved=reserved)
        yield confinement


def _reserved_names(cmd: str) -> tuple[str, ...]:
    """What is reserved while ``cmd`` runs: not ``.git`` for the command that creates it."""
    from .linux_containment import PROGRAM_FOLDERS
    from .macos_git import git_creates_repository

    if git_creates_repository(cmd):
        return tuple(name for name in PROGRAM_FOLDERS if name != ".git")
    return PROGRAM_FOLDERS


def _supports_bwrap_unshare_cgroup() -> bool:
    global _BWRAP_UNSHARE_CGROUP_SUPPORTED
    if _BWRAP_UNSHARE_CGROUP_SUPPORTED is not None:
        return _BWRAP_UNSHARE_CGROUP_SUPPORTED
    try:
        cp = subprocess.run(
            ["bwrap", "--help"],
            check=False,
            capture_output=True,
            **command_text(),
        )
    except OSError:
        _BWRAP_UNSHARE_CGROUP_SUPPORTED = False
        return False
    help_text = (cp.stdout or "") + (cp.stderr or "")
    _BWRAP_UNSHARE_CGROUP_SUPPORTED = cp.returncode == 0 and "--unshare-cgroup" in help_text
    return _BWRAP_UNSHARE_CGROUP_SUPPORTED


def _add_hardened_tls_bindings(args: list[str]) -> None:
    args.extend(["--dir", "/etc/ssl", "--dir", "/etc/ssl/certs"])
    if Path("/etc/ssl/certs").exists():
        args.extend(["--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs"])

    args.extend(["--dir", "/etc/pki", "--dir", "/etc/pki/tls", "--dir", "/etc/pki/tls/certs"])
    if Path("/etc/pki/tls/certs").exists():
        args.extend(["--ro-bind", "/etc/pki/tls/certs", "/etc/pki/tls/certs"])

    args.extend(["--dir", "/etc/ca-certificates"])
    if Path("/etc/ca-certificates").exists():
        args.extend(["--ro-bind", "/etc/ca-certificates", "/etc/ca-certificates"])


SEATBELT_EXECUTABLE = "/usr/bin/sandbox-exec"


def _validate_filesystem_access(value: str) -> None:
    if value not in {"read-only", "workspace-write"}:
        raise ConfigError(f"Unsupported sandbox filesystem policy: {value!r}")


@dataclass(frozen=True)
class SandboxBackendChoice:
    """Where shell commands run under some sandbox settings, decided in one place.

    ``backend`` is "host", "bwrap", "seatbelt", "windows-native", "windows-mxc", or None
    when the settings ask for a sandbox that this machine cannot provide. The native
    backend validates its helper in the runner builders and always fails closed.
    """

    backend: str | None
    unavailable_reason: str = ""
    requires_command_approval: bool = False


def select_shell_sandbox_backend(
    settings: ShellSandboxSettings,
    *,
    system: str | None = None,
    which: Callable[[str], str | None] | None = None,
    path_exists: Callable[[str], bool] | None = None,
) -> SandboxBackendChoice:
    """Pick the backend for ``settings``; the shell and background builders and the shell
    guards all use this, so they cannot disagree.

    ``auto`` prefers native Seatbelt on macOS and bubblewrap on Linux. When no
    backend is usable and ``unavailable_fallback`` is "ask", commands run on the host and
    each one needs the user's approval; with "refuse" nothing runs.
    Explicit Windows backends never fall back; their builders validate platform and helper.
    """
    _validate_filesystem_access(settings.filesystem_access)
    if settings.github_auth:
        current = (system if system is not None else platform.system()).lower()
        if (
            settings.mode != "strict"
            or not (
                (current == "windows" and settings.backend in {"auto", "windows-mxc"})
                or (current == "darwin" and settings.backend in {"auto", "seatbelt"})
            )
            or settings.network != "on"
            or not settings.clear_env
            or not settings.protect_repo_meta
            or not settings.safe_git_writes
        ):
            raise ConfigError(
                "GitHub authentication requires strict Windows MXC or macOS Seatbelt with networking and environment/metadata isolation; no host fallback is allowed."
            )
    if settings.additional_read_files:
        current = (system if system is not None else platform.system()).lower()
        supported = (current == "windows" and settings.backend in {"auto", "windows-mxc"}) or (
            current == "darwin" and settings.backend in {"auto", "seatbelt"}
        )
        if (
            settings.mode != "strict"
            or not supported
            or not settings.clear_env
            or not settings.protect_repo_meta
        ):
            raise ConfigError(
                "Exact read-file permissions require strict Windows MXC or macOS Seatbelt; "
                "no host fallback is allowed."
            )
    if settings.git_metadata_access:
        current = (system if system is not None else platform.system()).lower()
        # Seatbelt gives it to the command; under MXC the Git job does, for
        # one literal Git command (git_native.run).
        supported = (current == "windows" and settings.backend in {"auto", "windows-mxc"}) or (
            current == "darwin" and settings.backend in {"auto", "seatbelt"}
        )
        if (
            settings.mode != "strict"
            or not supported
            or not settings.clear_env
            or not settings.protect_repo_meta
        ):
            raise ConfigError(
                "Git metadata permissions require strict Windows MXC or macOS Seatbelt; "
                "no host fallback is allowed."
            )
    if (
        settings.network_domains is not None
        or settings.private_network_endpoints
        or settings.unix_sockets
        or settings.forward_env
        or settings.ssh_agent_socket
    ):
        current = (system if system is not None else platform.system()).lower()
        if (
            settings.mode != "strict"
            or settings.backend not in {"auto", "seatbelt"}
            or current != "darwin"
        ):
            raise ConfigError(
                "Scoped network, authentication and Git permissions require strict macOS Seatbelt; no host fallback is allowed."
            )
    if settings.mode == "off":
        return SandboxBackendChoice("host")
    from .host_runtime_policy import desktop_runtime_roots

    extended_roots = bool(
        settings.additional_workspace_roots
        or settings.additional_read_roots
        or settings.network_domains is not None
        or settings.private_network_endpoints
        or settings.unix_sockets
        or settings.additional_read_files
        or settings.forward_env
        or settings.ssh_agent_socket
        or settings.git_metadata_access
        or desktop_runtime_roots()
    )
    if extended_roots and (not settings.clear_env or not settings.protect_repo_meta):
        raise ConfigError(
            "Additional workspace folders require environment isolation and metadata protection."
        )
    if settings.backend in {"windows-native", "windows-mxc"}:
        # Keep explicit native containment even when general host fallback is enabled.
        # Helper validation belongs in the builders, not approval-policy inspection.
        return SandboxBackendChoice(settings.backend)
    # Looked up at call time, so a patched shutil.which or os.path.exists applies.
    which = which or shutil.which
    path_exists = path_exists or os.path.exists
    current = (system if system is not None else platform.system()).lower()
    if settings.backend == "auto" and current == "windows":
        return SandboxBackendChoice("windows-mxc")
    available = {
        "bwrap": current == "linux" and which("bwrap") is not None,
        "seatbelt": current == "darwin" and path_exists(SEATBELT_EXECUTABLE),
    }
    if settings.backend == "auto":
        backend = "seatbelt" if current == "darwin" else "bwrap"
        if not available[backend]:
            backend = None
        reason = "auto backend could not find a supported sandbox" if backend is None else ""
    else:
        backend = settings.backend if available.get(settings.backend) else None
        reason = {
            "bwrap": "bwrap backend selected, but bubblewrap is not available",
            "seatbelt": "seatbelt backend selected, but sandbox-exec is not available (macOS only)",
        }.get(settings.backend, f"unsupported shell sandbox backend: {settings.backend}")
    if backend is not None:
        if (
            settings.network_domains is not None
            or settings.private_network_endpoints
            or settings.unix_sockets
            or settings.additional_read_files
            or settings.forward_env
            or settings.ssh_agent_socket
            or settings.git_metadata_access
        ) and backend != "seatbelt":
            raise ConfigError("Network capability grants require macOS Seatbelt.")
        if settings.additional_read_roots and backend != "seatbelt":
            raise ConfigError("Operation-local read grants require macOS Seatbelt.")
        if extended_roots and backend not in {"bwrap", "seatbelt"}:
            raise ConfigError(
                "Additional sandbox workspace folders require Windows MXC/native, Linux/WSL bubblewrap or macOS Seatbelt; no host fallback is allowed."
            )
        return SandboxBackendChoice(backend)
    if extended_roots:
        raise ConfigError(
            "No sandbox supporting additional workspace folders is available; no host fallback is allowed."
        )
    if settings.unavailable_fallback == "ask" and settings.filesystem_access != "read-only":
        return SandboxBackendChoice("host", reason, requires_command_approval=True)
    return SandboxBackendChoice(None, reason)


def describe_shell_backend(
    choice: SandboxBackendChoice,
    *,
    system: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Name the shell that runs a command under ``choice``, for the model's prompt.

    It follows the runners built from the same choice: HostShellRunner passes the command
    with ``shell=True`` (%COMSPEC% on Windows, /bin/sh elsewhere), BwrapShellRunner runs
    ``sh -lc``, and SeatbeltShellRunner runs ``/bin/sh -c`` inside sandbox-exec.
    """
    if choice.backend == "host":
        current = (system if system is not None else platform.system()).lower()
        if current == "windows":
            env = os.environ if environ is None else environ
            shell = ntpath.basename(str(env.get("COMSPEC") or "")).lower() or "cmd.exe"
        else:
            shell = "sh"
        if choice.requires_command_approval:
            return f"{shell} (host, each command needs approval)"
        return f"{shell} (host)"
    if choice.backend == "bwrap":
        return "sh (bwrap sandbox)"
    if choice.backend == "seatbelt":
        return "sh (Seatbelt sandbox)"
    if choice.backend in {"windows-mxc", "windows-native"}:
        return f"Windows PowerShell (powershell.exe, {choice.backend} sandbox)"
    return "none (no usable sandbox, so shell commands are disabled)"


def seatbelt_command(
    cmd: str,
    *,
    root: Path,
    network: str,
    protect_repo_meta: bool,
    safe_git_writes: bool,
    filesystem_access: str = "workspace-write",
    additional_workspace_roots: tuple[str, ...] = (),
    temp_dir: Path | None = None,
    additional_read_roots: tuple[str, ...] = (),
    preview_access: str = "auto",
    network_proxy_port: int | None = None,
    unix_sockets: tuple[str, ...] = (),
    additional_read_files: tuple[str, ...] = (),
    git_metadata_access: bool = False,
    git_programs_protected: bool = True,
    runtime_paths: tuple[Path, ...] | None = None,
    check_preparation: Callable[[], None] = lambda: None,
) -> str:
    """``cmd`` wrapped in sandbox-exec, as one string for ``/bin/sh``.

    ``git_programs_protected`` is lifted only by a caller whose command a person
    decided on; see ``SeatbeltShellRunner.run``.
    """
    from .git_safe import separate_git_directories
    from .macos_git import (
        GIT_PROGRAM_ENTRIES,
        git_creates_repository,
        git_metadata_writes,
        literal_git_process,
    )
    from .macos_sandbox import policy_paths, runtime_read_paths
    from .macos_sandbox_owner import ownership_names

    _validate_filesystem_access(filesystem_access)
    check_preparation()
    root_abs = root.resolve()
    all_roots = tuple(
        dict.fromkeys((*allowed_roots(root_abs), *(Path(p) for p in additional_workspace_roots)))
    )
    protected: list[Path] = []
    git_argv = literal_git_process(cmd) if safe_git_writes else None
    # A literal Git command that only inspects keeps the metadata protected.
    metadata_writes = (git_argv is not None and git_metadata_writes(cmd)) or git_metadata_access
    # A literal Git command writes the repository's objects, refs and index.
    # What a later Git would run (configuration, hooks and the rest of
    # GIT_PROGRAM_ENTRIES) it changes only when a person decided on the
    # command, or when it creates a repository whose contents Git chooses.
    programs_protected = (
        metadata_writes
        and git_programs_protected
        and not git_metadata_access
        and not git_creates_repository(cmd)
    )
    if protect_repo_meta:
        for folder in all_roots:
            protected.extend(
                folder / name
                for name in _PROTECTED_REPO_META
                if name != ".git" or not metadata_writes
            )
            protected.extend(
                path
                for path, rel in _protected_repo_paths(folder)
                if rel != ".git" or not metadata_writes
            )
            # A .git file can keep the repository in a folder with another
            # name, which the name rules do not cover.
            separate = [
                path
                for path in separate_git_directories(folder)
                if any(path.is_relative_to(writable) for writable in all_roots)
            ]
            if not metadata_writes:
                protected.extend(separate)
            elif programs_protected:
                protected.extend(
                    path / name
                    for path in separate
                    for name in (*GIT_PROGRAM_ENTRIES, "modules", "worktrees")
                )
    if runtime_paths is None:
        runtime_paths = runtime_read_paths(
            os.environ.get("PATH"),
            workspace_roots=all_roots,
            check_preparation=check_preparation,
            developer_dir=os.environ.get("DEVELOPER_DIR"),
        )
    roots, policy, anchors = policy_paths(
        root_abs,
        additional_workspace_roots,
        readonly_roots=runtime_paths,
        protected=tuple(protected),
        additional_read_roots=additional_read_roots,
        filesystem_access=filesystem_access,
        check_preparation=check_preparation,
    )
    parameters = ["-D", f"WORKSPACE={root_abs}"]
    groups = {
        "FOLDER": roots[1:],
        "READ": (*policy.readonly_roots, *(Path(p) for p in additional_read_roots)),
        "PROTECTED": tuple(dict.fromkeys(p.resolve() for p in protected)),
        "PRIVATE": policy.private_roots,
        "READONLY": policy.readonly_roots,
        "ANCHOR": anchors,
        "SOCKET": tuple(Path(p) for p in unix_sockets),
        "FILE": tuple(Path(p) for p in additional_read_files),
    }
    for prefix, paths in groups.items():
        for index, path in enumerate(paths):
            parameters += ["-D", f"{prefix}_{index}={path}"]
    if temp_dir is not None:
        parameters += ["-D", f"TMPDIR={temp_dir.resolve()}"]
    owner_names = ownership_names(temp_dir) if temp_dir is not None else None
    if owner_names is not None:
        parameters += ["-D", f"OWNER_ALLOW={owner_names[0]}", "-D", f"OWNER_DENY={owner_names[1]}"]
    profile = seatbelt_profile(
        network=network,
        preview_access=preview_access,
        filesystem_access=filesystem_access,
        protected_path_count=len(groups["PROTECTED"]),
        extra_folder_count=len(roots) - 1,
        read_root_count=len(groups["READ"]),
        private_path_count=len(groups["PRIVATE"]),
        readonly_path_count=len(groups["READONLY"]),
        anchor_count=len(anchors),
        scratch=temp_dir is not None,
        protect_repo_meta=protect_repo_meta,
        git_metadata_writes=metadata_writes,
        git_programs_protected=programs_protected,
        read_file_count=len(additional_read_files),
        network_proxy_port=network_proxy_port,
        unix_socket_count=len(unix_sockets),
        ownership=owner_names is not None,
    )
    process = git_argv if git_argv is not None else ["/bin/sh", "-c", cmd]
    return shlex.join([SEATBELT_EXECUTABLE, *parameters, "-p", profile, *process])


@contextmanager
def seatbelt_execution(
    *,
    root: Path,
    cwd: Path,
    cmd: str,
    filesystem_access: str,
    network: str,
    clear_env: bool,
    protect_repo_meta: bool,
    safe_git_writes: bool,
    additional_workspace_roots: tuple[str, ...],
    additional_read_roots: tuple[str, ...] = (),
    preview_access: str = "auto",
    network_domains: tuple[str, ...] | None = None,
    private_network_endpoints: tuple[str, ...] = (),
    unix_sockets: tuple[str, ...] = (),
    additional_read_files: tuple[str, ...] = (),
    forward_env: tuple[str, ...] = (),
    ssh_agent_socket: str | None = None,
    git_metadata_access: bool = False,
    git_programs_protected: bool = True,
    check_preparation: Callable[[], None] | None = None,
):
    from .macos_git import global_preferences
    from .macos_sandbox import project_read_paths, runtime_read_paths
    from .sandbox_workspace import contains_workspace_path

    # Background starts also have a finite preparation budget. Foreground and
    # file-worker callers supply their command deadline and cancellation check.
    if check_preparation is None:
        preparation_deadline = time.monotonic() + 30

        def check_preparation() -> None:
            if time.monotonic() >= preparation_deadline:
                raise subprocess.TimeoutExpired(
                    cmd, 30, stderr="Sandbox preparation timed out before launch."
                )

    check_preparation()

    if not contains_workspace_path(
        root, cwd, (*additional_workspace_roots, *additional_read_roots)
    ):
        raise ConfigError("Seatbelt cwd must be inside an approved workspace.")
    with ExitStack() as lifetime:
        directory = lifetime.enter_context(
            # Darwin Unix socket paths are limited to 104 bytes. The per-user
            # /var/folders prefix leaves too little room for worker sockets.
            tempfile.TemporaryDirectory(
                prefix=f"alysis-seatbelt-{secrets.token_hex(16)}-", dir="/private/tmp"
            )
        )
        scratch = Path(directory).resolve()
        from .macos_sandbox_owner import MacSandboxOwner

        owner = MacSandboxOwner(scratch)
        (scratch / "home").mkdir()
        env = _sanitized_env(clear_env=clear_env)
        runtime_paths = runtime_read_paths(
            env.get("PATH"),
            workspace_roots=(*allowed_roots(root), *(Path(p) for p in additional_workspace_roots)),
            check_preparation=check_preparation,
            # Match the directory the command's own xcrun will choose.
            developer_dir=env.get("DEVELOPER_DIR"),
        )
        env.update(
            HOME=str(scratch / "home"), TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch)
        )
        from .macos_access import environment_names, file_identity

        for path in additional_read_files:
            file_identity(path)
        env.update({name: os.environ[name] for name in environment_names(forward_env)})
        if ssh_agent_socket is not None:
            if ssh_agent_socket not in unix_sockets:
                raise ConfigError("SSH agent forwarding requires its exact approved socket.")
            env["SSH_AUTH_SOCK"] = ssh_agent_socket
        proxy_port = None
        if network_domains is not None or private_network_endpoints:
            from .ide.browser_egress_proxy import BrowserEgressProxy
            from .macos_network import endpoint_pairs, proxy_environment
            from .macos_network import network_domains as validate_domains

            if network != "on":
                raise ConfigError("Domain-scoped command access requires network permission.")
            proxy = lifetime.enter_context(
                BrowserEgressProxy(
                    require_authentication=True,
                    allowed_hosts=frozenset(validate_domains(network_domains))
                    if network_domains
                    else frozenset(),
                    allowed_private_endpoints=endpoint_pairs(private_network_endpoints),
                )
            )
            proxy_port = proxy.port
            env.update(proxy_environment(proxy.proxy_url))
        if unix_sockets:
            from .macos_network import socket_identity

            for path in unix_sockets:
                identity = socket_identity(path)
                if identity.path != path:
                    raise ConfigError("Daemon socket paths must be canonical.")
        # Git may be launched by any contained program, including the fixed
        # read worker. Its private configuration must not depend on recognizing
        # the outer command. Metadata write authority remains separate below.
        preferences = global_preferences(
            cwd, writable=(*allowed_roots(root), *map(Path, additional_workspace_roots))
        )
        ignored = scratch / "home" / ".gitignore"
        ignored.write_bytes(preferences.ignored)
        (scratch / "home" / ".gitconfig").write_bytes(
            preferences.config + f'[core]\nexcludesFile = "{ignored}"\n'.encode()
        )
        env.update(
            GIT_CONFIG_GLOBAL=str(scratch / "home" / ".gitconfig"),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_TERMINAL_PROMPT="0",
            # Git children must not probe an unapproved parent repository when
            # the selected project has no .git of its own.
            GIT_CEILING_DIRECTORIES=os.pathsep.join(
                str(Path(path).resolve().parent)
                for path in (*allowed_roots(root), *additional_workspace_roots)
            ),
        )
        wrapped = seatbelt_command(
            cmd,
            root=root,
            network=network,
            protect_repo_meta=protect_repo_meta,
            safe_git_writes=safe_git_writes,
            filesystem_access=filesystem_access,
            additional_workspace_roots=additional_workspace_roots,
            additional_read_roots=additional_read_roots,
            preview_access=preview_access,
            temp_dir=scratch,
            network_proxy_port=proxy_port,
            unix_sockets=unix_sockets,
            additional_read_files=additional_read_files,
            git_metadata_access=git_metadata_access,
            git_programs_protected=git_programs_protected,
            runtime_paths=runtime_paths,
            check_preparation=check_preparation,
        )
        project_read_paths(
            scratch / "home",
            (*runtime_paths, *(Path(p) for p in (*additional_read_roots, *additional_read_files))),
            user_home=Path.home().resolve(),
        )
        from .terminal_ownership import TerminalOwnershipLedger, seatbelt_scratch_cleanup_id

        ledger = TerminalOwnershipLedger()
        ownership_handle = ledger.track(
            child_pid=None,
            termination_mode="resource",
            posix_pgid=None,
            cleanup_kind="seatbelt-scratch",
            cleanup_id=seatbelt_scratch_cleanup_id(scratch),
        )
        if ownership_handle is None:
            raise ConfigError("Could not persist Seatbelt command ownership before launch.")
        try:
            check_preparation()
            yield wrapped, env, owner
        finally:
            if not owner.terminate():
                raise CommandCleanupError(cmd)
            owner.release_records()
            ledger.release(ownership_handle)


@dataclass(frozen=True)
class SeatbeltShellRunner:
    github_auth: bool = False
    filesystem_access: str = "workspace-write"
    additional_workspace_roots: tuple[str, ...] = ()
    additional_read_roots: tuple[str, ...] = ()
    network_domains: tuple[str, ...] | None = None
    private_network_endpoints: tuple[str, ...] = ()
    unix_sockets: tuple[str, ...] = ()
    additional_read_files: tuple[str, ...] = ()
    forward_env: tuple[str, ...] = ()
    ssh_agent_socket: str | None = None
    git_metadata_access: bool = False
    preview_access: str = "auto"
    clear_env: bool = True
    network: str = "off"
    protect_repo_meta: bool = True
    safe_git_writes: bool = True
    process_group_registry: ProcessGroupRegistry | None = None
    close_stdin: bool = False

    def run(
        self,
        *,
        root: Path,
        cwd: Path,
        cmd: str,
        timeout_s: int,
        cancel_check: Callable[[], bool] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        credential = None
        if self.github_auth:
            from .macos_github_auth import validate_command

            if not (
                self.clear_env
                and self.protect_repo_meta
                and self.safe_git_writes
                and self.network == "on"
            ):
                raise ConfigError(
                    "GitHub authentication requires contained Git with reviewed networking."
                )
            validate_command(cmd)
        deadline = time.monotonic() + timeout_s
        # The guard lets a command skip the person exactly when this scope has
        # no route to a remote, so that is when a Git command must not be able
        # to change what a later Git runs. With a route, a person decided.
        programs_protected = seatbelt_scope_has_no_remote_route(self)

        def check_preparation() -> None:
            if cancel_check is not None and cancel_check():
                raise CommandCancelledError(cmd)
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(
                    cmd, timeout_s, stderr="Sandbox preparation timed out before launch."
                )

        with seatbelt_execution(
            root=root,
            cwd=cwd,
            cmd=cmd,
            filesystem_access=self.filesystem_access,
            additional_workspace_roots=self.additional_workspace_roots,
            additional_read_roots=self.additional_read_roots,
            preview_access=self.preview_access,
            clear_env=self.clear_env,
            network=self.network,
            protect_repo_meta=self.protect_repo_meta,
            safe_git_writes=self.safe_git_writes,
            network_domains=self.network_domains,
            private_network_endpoints=self.private_network_endpoints,
            unix_sockets=self.unix_sockets,
            additional_read_files=self.additional_read_files,
            forward_env=self.forward_env,
            ssh_agent_socket=self.ssh_agent_socket,
            git_metadata_access=self.git_metadata_access,
            git_programs_protected=programs_protected,
            check_preparation=check_preparation,
        ) as (wrapped, env, owner):
            if self.github_auth:
                from .macos_github_auth import load_credential

                credential = load_credential(
                    workspace_roots=(
                        *allowed_roots(root),
                        *(Path(p) for p in self.additional_workspace_roots),
                    )
                )
                credential.configure(env)
                check_preparation()
            try:
                completed = run_in_tracked_process_group(
                    wrapped,
                    shell=True,
                    cwd=str(cwd),
                    env=env,
                    timeout=max(0, deadline - time.monotonic()),
                    registry=self.process_group_registry,
                    origin="shell_run:seatbelt",
                    track_descendants=True,
                    process_owner=owner,
                    popen_factory=owner.spawn,
                    command_label=cmd,
                    stdin=subprocess.DEVNULL if self.close_stdin else None,
                    cancel_check=cancel_check,
                )
            except (subprocess.TimeoutExpired, CommandCancelledError) as exc:
                if credential is not None:
                    for name in ("output", "stderr"):
                        value = getattr(exc, name, None)
                        if isinstance(value, bytes):
                            value = value.decode("utf-8", errors="replace")
                        if isinstance(value, str):
                            setattr(exc, name, credential.redact(value))
                raise
            if credential is not None:
                completed.stdout = credential.redact(completed.stdout)
                completed.stderr = credential.redact(completed.stderr)
            if self.protect_repo_meta and not self.git_metadata_access:
                from .macos_git import git_creates_repository, git_metadata_writes

                # Report the policy actually applied, without guessing the cause
                # from localized stderr or automatically rerunning side effects.
                if self.safe_git_writes and git_metadata_writes(cmd):
                    if not programs_protected or git_creates_repository(cmd):
                        return completed
                    # Git reports a refused configuration write and can still
                    # exit 0, so the applied policy accompanies every outcome.
                    completed.sandbox_policy = {
                        "backend": "seatbelt",
                        "filesystem_access": self.filesystem_access,
                        "git_metadata": "writable except configuration, hooks and rebase state",
                    }
                    if completed.returncode:
                        completed.sandbox_policy["guidance"] = (
                            "Policy context, not a diagnosis of this exit code: this Git command "
                            "could write the repository's objects, refs and index, but not its "
                            "configuration, hooks, a rebase in progress or the .git entry itself. "
                            "A command that needs those (config, remote, clone, rebase, upstream "
                            "tracking, renaming a branch, submodule or worktree setup) needs "
                            "operation-only permissions.git_metadata=true, which a person approves. "
                            "A plain git init creates a repository only as a command of its own. "
                            "Inspect partial effects before retrying."
                        )
                elif completed.returncode:
                    completed.sandbox_policy = {
                        "backend": "seatbelt",
                        "filesystem_access": self.filesystem_access,
                        "git_metadata": "protected",
                        "guidance": (
                            "Policy context, not a diagnosis of this exit code: folder-write "
                            "permissions do not grant Git metadata writes to mixed shell commands. "
                            "Use cwd with a literal Git command, or request operation-only "
                            "permissions.git_metadata=true for the entire exact script when "
                            "metadata writes are needed. Inspect partial effects before retrying."
                        ),
                    }
            return completed


def _emit_warning(message: str, *, warning_callback: Callable[[str], None] | None) -> None:
    if warning_callback is not None:
        warning_callback(message)
        return
    print(f"[alysis] {message}", file=sys.stderr)


def seatbelt_scope_has_no_remote_route(scope: object) -> bool:
    """Whether Seatbelt leaves a command run under ``scope`` no route to a remote.

    ``scope`` is launcher settings or the Seatbelt runner that executes the
    command. True only with networking off and nothing that reopens a route or
    lets the command stage one for later: no domain proxy, private endpoint,
    loopback preview, host socket, exact read file, forwarded variable, SSH
    agent, GitHub authentication or writable Git metadata, and a cleared
    environment. The profile then denies every IP connection, loopback
    included, and every socket outside the project and the command's scratch
    folder. A literal Git command still writes objects, refs and the index,
    never configuration, hooks or the other ``GIT_PROGRAM_ENTRIES``, so it
    cannot stage a program for a later Git either. Other backends, the host
    and unknown objects are never certified.
    """
    if isinstance(scope, ShellSandboxSettings):
        try:
            choice = select_shell_sandbox_backend(scope)
        except ConfigError:
            return False
        if (
            scope.mode != "strict"
            or getattr(choice, "backend", None) != "seatbelt"
            or getattr(choice, "requires_command_approval", False)
        ):
            return False
    elif not isinstance(scope, SeatbeltShellRunner):
        return False
    return (
        scope.network == "off"
        and scope.network_domains is None
        and not scope.private_network_endpoints
        and not scope.unix_sockets
        and not scope.additional_read_files
        and not scope.forward_env
        and scope.ssh_agent_socket is None
        and not scope.github_auth
        and not scope.git_metadata_access
        and scope.preview_access == "auto"
        and scope.clear_env
        and scope.protect_repo_meta
    )


def linux_scope_has_no_remote_route(scope: object) -> str | None:
    """The Linux sandbox that leaves a command under ``scope`` no route to a remote.

    ``scope`` is launcher settings or the runner that executes the command.
    The conditions are those of ``seatbelt_scope_has_no_remote_route``, as far
    as these backends have the access in question, and one more each. Network
    and mount namespaces do not cover everything a command can reach, so
    Bubblewrap needs the hardened profile, a system call filter for this
    machine and a user other than root. Background runners are never certified,
    although Bubblewrap gives them the same limits (``bwrap_scope_is_closed``).
    A network counts as none where its launcher says that it ends in the machine
    (``network_leads_out``).
    What the project folder holds and what the command is are separate
    questions (``linux_containment``). WSL can start Windows programs, and the
    sandbox was not measured there.
    Subclasses, the host and unknown objects are never certified.
    """
    if isinstance(scope, ShellSandboxSettings):
        try:
            choice = select_shell_sandbox_backend(scope)
        except ConfigError:
            return None
        backend = getattr(choice, "backend", None)
        if (
            scope.mode != "strict"
            or getattr(choice, "requires_command_approval", False)
            or scope.network_domains is not None
            or scope.private_network_endpoints
            or scope.unix_sockets
            or scope.additional_read_roots
            or scope.additional_read_files
            or scope.forward_env
            or scope.ssh_agent_socket is not None
            or scope.github_auth
            or scope.git_metadata_access
            or scope.preview_access != "auto"
        ):
            return None
        profile = scope.bwrap_profile
    elif type(scope) is BwrapShellRunner:
        backend, profile = "bwrap", scope.profile
    else:
        return None
    if network_leads_out(scope.network) or not scope.clear_env or not scope.protect_repo_meta:
        return None
    from .linux_containment import bubblewrap_confines_commands

    if backend != "bwrap":
        return None
    closed = bwrap_scope_is_closed(
        network=scope.network,
        clear_env=scope.clear_env,
        protect_repo_meta=scope.protect_repo_meta,
        profile=profile,
    )
    return backend if closed and bubblewrap_confines_commands() else None


# The sandboxes that bound a command by leaving it no route to a remote.
NO_ROUTE_BACKENDS = frozenset({"seatbelt", "bwrap"})


def contained_backend(scope: object, *, reviewed_access: bool = False) -> str | None:
    """The sandbox that bounds a command run under ``scope``, if a proven one does.

    One question for every platform, answered per backend from what that
    backend was measured to enforce. Seatbelt on macOS and Bubblewrap on
    Linux: nothing in ``scope`` reopens a route to a remote. MXC on Windows:
    nothing in ``scope`` hands the command credentials, and its network is off
    unless ``reviewed_access`` says a grant that went through the access review
    opened it. Returns the backend's name so the caller can ask that platform's
    question about Git metadata.
    The legacy Windows helper, the host and unknown objects return None.
    """
    if not reviewed_access:
        if seatbelt_scope_has_no_remote_route(scope):
            return "seatbelt"
        if backend := linux_scope_has_no_remote_route(scope):
            return backend
    from .windows_mxc import mxc_scope_bounds_command

    if mxc_scope_bounds_command(scope, reviewed_access=reviewed_access):
        return "windows-mxc"
    return None


def with_closed_stdin(runner: ShellRunner) -> ShellRunner:
    """Return an equivalent runner that never inherits the caller's stdin.

    Automated callers such as verification must not be able to block on an
    interactive prompt: nobody is watching the terminal, so a command that asks
    a question would otherwise wait until its timeout. Runners that do not
    execute anything (disabled/lazy) are returned unchanged.
    """

    if is_dataclass(runner) and any(field.name == "close_stdin" for field in fields(runner)):
        return replace(runner, close_stdin=True)  # type: ignore[type-var]
    return runner


def execution_scope_fingerprint(runner: object) -> str | None:
    """Identify a known execution scope without exposing environment values.

    Resolve only an already-used lazy runner. Custom runners stay incomparable.
    Process tracking, callbacks and stdin handling do not change the filesystem,
    environment or isolation policy used to compare verification executions.
    """
    from .windows_mxc import WindowsMxcRunner
    from .windows_sandbox import WindowsNativeRunner

    if type(runner) is LazyShellRunner:
        runner = runner._runner
    if type(runner) not in {
        HostShellRunner,
        BwrapShellRunner,
        SeatbeltShellRunner,
        WindowsNativeRunner,
        WindowsMxcRunner,
    }:
        return None
    ignored = {"process_group_registry", "warning_callback", "close_stdin"}
    settings = {
        item.name: getattr(runner, item.name) for item in fields(runner) if item.name not in ignored
    }
    settings = {
        key: asdict(value) if is_dataclass(value) else value for key, value in settings.items()
    }
    context = (
        type(runner).__module__,
        type(runner).__qualname__,
        settings,
        sorted(os.environ.items()),
    )
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


def build_shell_runner_from_settings(
    settings: ShellSandboxSettings,
    root: Path,
    warning_callback: Callable[[str], None] | None = None,
    *,
    process_group_registry: ProcessGroupRegistry | None = None,
) -> ShellRunner:
    _ = root.resolve()

    choice = select_shell_sandbox_backend(settings)
    if choice.backend == "host":
        return HostShellRunner(
            additional_workspace_roots=settings.additional_workspace_roots,
            process_group_registry=process_group_registry,
            requires_command_approval=choice.requires_command_approval,
        )
    if choice.backend == "windows-mxc":
        from .windows_mxc import WindowsMxcRunner, resolve_helper

        resolve_helper()
        return WindowsMxcRunner(settings)
    if choice.backend == "windows-native":
        from .windows_sandbox import WindowsNativeRunner, resolve_helper

        resolve_helper()
        return WindowsNativeRunner(settings)
    if choice.backend == "bwrap":
        return BwrapShellRunner(
            additional_workspace_roots=settings.additional_workspace_roots,
            filesystem_access=settings.filesystem_access,
            network=settings.network,
            clear_env=settings.clear_env,
            profile=settings.bwrap_profile,
            protect_repo_meta=settings.protect_repo_meta,
            safe_git_writes=settings.safe_git_writes,
            process_group_registry=process_group_registry,
        )
    if choice.backend == "seatbelt":
        return SeatbeltShellRunner(
            github_auth=settings.github_auth,
            network_domains=settings.network_domains,
            private_network_endpoints=settings.private_network_endpoints,
            unix_sockets=settings.unix_sockets,
            additional_read_files=settings.additional_read_files,
            forward_env=settings.forward_env,
            ssh_agent_socket=settings.ssh_agent_socket,
            git_metadata_access=settings.git_metadata_access,
            additional_read_roots=settings.additional_read_roots,
            preview_access=settings.preview_access,
            filesystem_access=settings.filesystem_access,
            additional_workspace_roots=settings.additional_workspace_roots,
            clear_env=settings.clear_env,
            network=settings.network,
            protect_repo_meta=settings.protect_repo_meta,
            safe_git_writes=settings.safe_git_writes,
            process_group_registry=process_group_registry,
        )
    if settings.mode == "warn":
        disabled_reason = (
            f"Shell sandbox unavailable ({choice.unavailable_reason}); host fallback is disabled."
        )
        _emit_warning(disabled_reason, warning_callback=warning_callback)
        return DisabledShellRunner(reason=disabled_reason)
    raise ConfigError(
        "Shell sandbox strict mode is enabled, but no usable backend is available: "
        f"{choice.unavailable_reason}. Install bubblewrap (Linux), or set "
        "ALYSIS_SHELL_SANDBOX_MODE=off for explicit unsafe host execution, or "
        "ALYSIS_SHELL_SANDBOX_FALLBACK=ask to approve each command. "
        "Run `alysis doctor sandbox` for a guided diagnosis or "
        "`alysis setup sandbox` to install bubblewrap."
    )


def build_shell_runner(
    cfg: AppConfig,
    root: Path,
    warning_callback: Callable[[str], None] | None = None,
) -> ShellRunner:
    settings = resolve_shell_sandbox_settings(cfg)
    return build_shell_runner_from_settings(settings, root, warning_callback=warning_callback)
