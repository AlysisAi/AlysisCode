"""What Bubblewrap needs before a command in it has no route to a remote.

It gives a command its own network, processes and folders. That leaves what
Linux does not put in a namespace, and what a later Git or this engine would
run from the project. ``sandbox_runner.linux_scope_has_no_remote_route`` is the
question both the command guard and the runners ask; the answers are here.
"""

from __future__ import annotations

import errno
import os
import platform
import re
import stat
import struct
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from .bubblewrap_owner import Reserved, folder_mark_kept, give_back, mark_reservation
from .config import ConfigError

# Entries of a project folder that name programs for somebody outside the
# sandbox: Git takes configuration and hooks from the first, this engine takes
# hooks, tools and servers from the second.
PROGRAM_FOLDERS = (".git", ".alysis")

# ---------------------------------------------------------------------------
# System calls. Bubblewrap applies no filter of its own.

# linux/audit.h, and the numbers each architecture gives the calls below
# (asm/unistd.h). A 64-bit kernel also runs the programs of its 32-bit ABI.
_ARCHITECTURES: dict[int, dict[str, int]] = {
    0xC000003E: {  # x86_64
        "socket": 41,
        "clone": 56,
        "add_key": 248,
        "request_key": 249,
        "keyctl": 250,
        "unshare": 272,
        "setns": 308,
        "io_uring_setup": 425,
        "clone3": 435,
    },
    0x40000003: {  # i386
        "socketcall": 102,
        "clone": 120,
        "add_key": 286,
        "request_key": 287,
        "keyctl": 288,
        "unshare": 310,
        "setns": 346,
        "socket": 359,
        "io_uring_setup": 425,
        "clone3": 435,
    },
    0xC00000B7: {  # aarch64
        "unshare": 97,
        "socket": 198,
        "add_key": 217,
        "request_key": 218,
        "keyctl": 219,
        "clone": 220,
        "setns": 268,
        "io_uring_setup": 425,
        "clone3": 435,
    },
    0x40000028: {  # arm
        "clone": 120,
        "socket": 281,
        "add_key": 309,
        "request_key": 310,
        "keyctl": 311,
        "unshare": 337,
        "setns": 375,
        "io_uring_setup": 425,
        "clone3": 435,
    },
}
_MACHINES = {"x86_64": (0xC000003E, 0x40000003), "aarch64": (0xC00000B7, 0x40000028)}
_X32_CALLS = 0x40000000  # x86_64 numbers from here on are the x32 ABI's

# The kernel scopes these families to the network namespace (or, for a path, to
# the mounts). Others are not: AF_VSOCK reaches the hypervisor and any listener
# on this machine from a sandbox without a network.
_NAMESPACED_FAMILIES = (1, 2, 10, 16)  # unix, inet, inet6, netlink
_CLONE_NEWUSER = 0x10000000
_SOCKETCALL_SOCKET = 1
# Errno values of the Linux ABI, spelled out: the module is also imported (and
# the filter checked) on systems that number them differently.
_EPERM, _ENOSYS, _EAFNOSUPPORT = 1, 38, 97

_LOAD, _JUMP_EQUAL, _JUMP_AT_LEAST, _JUMP_BITS, _RETURN = 0x20, 0x15, 0x35, 0x45, 0x06
_NUMBER, _ARCHITECTURE, _ARGUMENT = 0, 4, 16  # offsets in struct seccomp_data
_ALLOW, _ERROR = 0x7FFF0000, 0x00050000

_Instruction = tuple[int, int, int, int]


def _return(value: int) -> _Instruction:
    return (_RETURN, 0, 0, value)


def _when(test: int, value: int, then: list[_Instruction]) -> list[_Instruction]:
    """``then`` if the loaded word passes ``test``; it must return on every path."""
    return [(test, 0, len(then), value), *then]


def _architecture_rules(architecture: int, calls: dict[str, int]) -> list[_Instruction]:
    refuse = [_return(_ERROR | _EPERM)]
    argument = (_LOAD, 0, 0, _ARGUMENT)
    rules: list[_Instruction] = [(_LOAD, 0, 0, _NUMBER)]
    if architecture == 0xC000003E:
        rules += _when(_JUMP_AT_LEAST, _X32_CALLS, refuse)
    # The kernel keyrings are the person's own, and a key request can make the
    # kernel start a helper outside the sandbox, a name lookup included.
    # io_uring opens sockets without the socket call.
    for name in ("add_key", "request_key", "keyctl", "io_uring_setup", "setns"):
        rules += _when(_JUMP_EQUAL, calls[name], refuse)
    # A user namespace of its own lets a command drop the sandbox's mounts and
    # then move a write-protected folder away. clone3 passes its flags in
    # memory, where a filter cannot read them; callers fall back to clone.
    rules += _when(_JUMP_EQUAL, calls["clone3"], [_return(_ERROR | _ENOSYS)])
    new_user_namespace = [
        argument,
        *_when(_JUMP_BITS, _CLONE_NEWUSER, refuse),
        _return(_ALLOW),
    ]
    for name in ("clone", "unshare"):
        rules += _when(_JUMP_EQUAL, calls[name], new_user_namespace)
    family = [argument]
    for number in _NAMESPACED_FAMILIES:
        family += _when(_JUMP_EQUAL, number, [_return(_ALLOW)])
    rules += _when(_JUMP_EQUAL, calls["socket"], [*family, _return(_ERROR | _EAFNOSUPPORT)])
    if "socketcall" in calls:
        # Its family is in memory as well. Programs use the socket call first.
        rules += _when(
            _JUMP_EQUAL,
            calls["socketcall"],
            [argument, *_when(_JUMP_EQUAL, _SOCKETCALL_SOCKET, refuse), _return(_ALLOW)],
        )
    return [*rules, _return(_ALLOW)]


@lru_cache(maxsize=4)
def _filter_for(machine: str) -> bytes | None:
    architectures = _MACHINES.get(machine)
    if architectures is None:
        return None
    program: list[_Instruction] = [(_LOAD, 0, 0, _ARCHITECTURE)]
    for architecture in architectures:
        program += _when(
            _JUMP_EQUAL,
            architecture,
            _architecture_rules(architecture, _ARCHITECTURES[architecture]),
        )
    program.append(_return(_ERROR | _EPERM))
    return b"".join(struct.pack("=HBBI", *instruction) for instruction in program)


def command_filter() -> bytes | None:
    """The seccomp program for ``bwrap --seccomp``, or None where there is none to give.

    It refuses the calls that reach past the sandbox's namespaces and allows
    every other one. None on an architecture whose numbers are not known here.
    """
    if platform.system() != "Linux":
        return None
    return _filter_for(platform.machine())


def _runs_as_root() -> bool:
    return 0 in (os.getuid(), os.geteuid())


def bubblewrap_confines_commands() -> bool:
    """Whether a command in Bubblewrap may skip the person, as far as the sandbox decides.

    Root's command gets the same limits, and ``root_limits`` besides. The
    kernel still treats its user id unlike any other, and what that opens was
    not measured as a whole, so a person keeps deciding about it.
    """
    return command_filter() is not None and not _runs_as_root()


def root_limits(proc: Path = Path("/proc")) -> list[str]:
    """The bwrap options that take from root's command what another user's never has.

    bwrap drops every capability of a normal user's command and leaves root's
    all of them; with those it can unmount what protects a folder. Without
    them root still owns the kernel's settings, and some of those name a
    program that the kernel starts outside the sandbox. bwrap protects a few
    and leaves ``/proc/sys`` writable, so everything in ``/proc`` that is not
    about a process becomes read-only. These belong after ``--proc``.
    """
    # bwrap goes by the real user id, and refuses --cap-drop from another user.
    if not hasattr(os, "getuid") or os.getuid() != 0:
        return []
    options = ["--cap-drop", "ALL"]
    with os.scandir(proc) as entries:
        for entry in sorted(entries, key=lambda entry: entry.name):
            if entry.name.isdecimal() or entry.is_symlink():
                continue
            if entry.is_dir() or entry.stat().st_mode & 0o222:
                options += ["--ro-bind", entry.path, f"/proc/{entry.name}"]
    return options


@contextmanager
def filter_descriptor(program: bytes) -> Iterator[int]:
    """``program`` in a pipe, for a child that reads it to the end."""
    reader, writer = os.pipe()
    try:
        try:
            # Far below what a pipe holds, so this never waits for the reader.
            os.write(writer, program)
        finally:
            os.close(writer)
        yield reader
    finally:
        os.close(reader)


# ---------------------------------------------------------------------------
# What a running command is kept from changing.


def _mounts(process: str) -> Iterator[tuple[str, str, str, bool]]:
    """Of each mount ``process`` sees: device, folder there, place, and whether it is read-only."""
    with open(f"/proc/{process}/mountinfo", encoding="utf-8", errors="surrogateescape") as listing:
        for line in listing:
            _, _, device, source, place, options, *_ = line.split(" ")
            yield device, _unescaped(source), _unescaped(place), "ro" in options.split(",")


def _unescaped(name: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda code: chr(int(code[1], 8)), name)


def held_by_running_commands(paths: Iterable[Path]) -> frozenset[Path]:
    """Which of ``paths`` the sandbox of a running command shows it read-only.

    That hold is on the file, not on its name: once another file takes the name, or the file is
    removed, the command can write there. The kernel lists the mounts of every program of this
    user, so this also finds the commands of another chat or engine.
    """
    wanted: dict[tuple[str, str], Path] = {}
    own = sorted(_mounts("self"), key=lambda mount: len(mount[2]))
    for path in paths:
        device, source, place, _ = next(
            mount for mount in reversed(own) if path.is_relative_to(mount[2])
        )
        wanted[device, str(Path(source, path.relative_to(place)))] = path
    held: set[Path] = set()
    seen = {os.readlink("/proc/self/ns/mnt")}
    for process in os.listdir("/proc") if wanted else ():
        if not process.isdigit():
            continue
        try:
            if (view := os.readlink(f"/proc/{process}/ns/mnt")) in seen:
                continue
            seen.add(view)
            held.update(
                wanted[device, source]
                for device, source, _, read_only in _mounts(process)
                if read_only and (device, source) in wanted
            )
        except OSError:
            continue  # it has ended, or belongs to another user
    return frozenset(held)


# ---------------------------------------------------------------------------
# Sockets and pipes of programs outside the sandbox.


def outside_channels(
    roots: Iterable[Path], *, system_roots: tuple[Path, ...], check_preparation: Callable[[], None]
) -> tuple[Path, ...]:
    """Sockets and named pipes below the folders a command is shown for its tools.

    A read-only mount does not stop a command from connecting to a socket or
    writing to a pipe, and whoever listens there is outside the sandbox.
    Installed tools are searched. The system folders belong to the
    administrator and are large: there the kernel's own list of sockets is used.
    """
    channels: dict[Path, None] = {}
    pending = [
        root
        for root in dict.fromkeys(roots)
        if not any(root.is_relative_to(system) for system in system_roots)
    ]
    try:
        while pending:
            check_preparation()
            path = pending.pop()
            mode = path.lstat().st_mode
            if stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode):
                channels[path] = None
            elif stat.S_ISDIR(mode):
                with os.scandir(path) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif not entry.is_file(follow_symlinks=False) and not entry.is_symlink():
                            channels[Path(entry.path)] = None
        with open("/proc/net/unix", encoding="utf-8", errors="surrogateescape") as listing:
            for line in listing:
                name = line.rstrip("\n").partition("/")[2]
                path = Path("/" + name)
                if (
                    name
                    and any(path.is_relative_to(system) for system in system_roots)
                    and path.exists()
                ):
                    channels[path] = None
    except OSError as exc:
        raise ConfigError("Cannot inspect the sandbox runtime scope.") from exc
    return tuple(channels)


# ---------------------------------------------------------------------------
# What a later Git, or this engine, runs from the project.


def receives_git_metadata(cmd: str) -> bool:
    """Whether a runner gives ``cmd`` a Git directory it can write as a whole.

    A literal Git command that changes the repository gets it, configuration
    and hooks included, and a hook or filter it starts can leave a program
    there. Linux has no way to withhold just those names: Git stops at an
    empty ``commondir`` or ``rebase-merge``, so the absent ones cannot be held.
    A plain ``git init`` makes a new Git directory.
    """
    from .macos_git import git_creates_repository
    from .sandbox_runner import is_safe_repo_meta_git_command

    return is_safe_repo_meta_git_command(cmd) or git_creates_repository(cmd)


def _ignores_case(folder: Path) -> bool:
    """Whether ``folder`` finds an entry under its name in another case.

    Such a folder is shared from another system, or has a file system made for
    one. Asked of an entry in it, else of the folder or the nearest parent on
    the same file system. Yes where nothing there can tell.
    """
    device = folder.stat().st_dev
    names = os.listdir(folder)
    while True:
        for name in names:
            other = name.swapcase()
            if not name.isascii() or other == name or other in names:
                continue
            try:
                os.lstat(folder / other)
                return True
            except FileNotFoundError:
                pass
            if os.path.lexists(folder / name):  # it is still there, so that was an answer
                return False
        if folder.parent == folder or folder.parent.stat().st_dev != device:
            return True
        names, folder = [folder.name], folder.parent


def program_folders_exposed(roots: Iterable[Path], *, timeout_s: float = 10.0) -> bool:
    """Whether a command could change what a later Git or this engine runs.

    The runners write-protect exact paths: the ``PROGRAM_FOLDERS`` directly in
    each project folder. That does not cover one that is a link, a ``.git``
    file that names a Git directory inside the project, one with a second name
    (``.GIT`` where the folder ignores case), or another repository in a
    subfolder (a submodule, a linked worktree, a nested clone). Anything that
    prevents an answer counts as yes.
    """
    from .git_safe import separate_git_directories

    deadline = time.monotonic() + timeout_s
    try:
        folders = tuple(dict.fromkeys(Path(root).resolve() for root in roots))
        for folder in folders:
            for name in PROGRAM_FOLDERS:
                if (folder / name).is_symlink():
                    return True
            if _ignores_case(folder):
                return True
            for directory in separate_git_directories(folder, name_rule=False, enclosing=True):
                if any(
                    directory.is_relative_to(other) or other.is_relative_to(directory)
                    for other in folders
                ):
                    return True
            pending = [os.fspath(folder)]
            while pending:
                if time.monotonic() >= deadline:
                    return True
                current = pending.pop()
                top = current == os.fspath(folder)
                with os.scandir(current) as entries:
                    for entry in entries:
                        if top and entry.name in PROGRAM_FOLDERS:
                            continue
                        if entry.name.casefold() == ".git":
                            return True
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
    except (OSError, RuntimeError, ValueError):
        return True
    return False


def _make_reservation(path: Path, *, root: Path) -> None:
    if path.parent != root:
        try:
            path.parent.mkdir()
            mark_reservation(path.parent)
        except FileExistsError:
            pass
    with folder_mark_kept(path.parent):
        path.mkdir()
        mark_reservation(path)


def _reserve(path: Path, check_preparation: Callable[[], None], *, root: Path) -> int | None:
    """Put an empty folder at an absent ``path`` and hold it; None if there is something."""
    import fcntl

    if any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root)):
        return None
    while True:
        check_preparation()
        try:
            _make_reservation(path, root=root)
        except FileExistsError:
            pass
        except FileNotFoundError:
            if not root.is_dir():
                return None
            continue  # another command just gave its parent back
        except NotADirectoryError:
            return None
        except OSError as exc:
            if exc.errno == errno.EROFS or path.parent.stat().st_uid != os.geteuid():
                return None  # the command, the same user, cannot create it either
            raise ConfigError(f"Cannot protect {path.name} in the project folder.") from exc
        try:
            held = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            continue  # another command just gave it back
        except OSError:
            return None  # a file or a link: not a reservation
        keep = False
        try:
            if os.listdir(held):
                return None
            try:
                fcntl.flock(held, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.01)
                continue
            except OSError:
                # No locks here. Giving it back would then need one too, so it stays.
                keep = True
                return held
            try:
                keep = os.path.samestat(path.stat(follow_symlinks=False), os.fstat(held))
            except FileNotFoundError:
                keep = False
            if keep:
                if path.name in PROGRAM_FOLDERS:
                    mark_reservation(held)  # left empty, by whomever, it goes with this command
                return held
        finally:
            if not keep:
                os.close(held)


@contextmanager
def program_folders_reserved(
    roots: Iterable[Path],
    *,
    names: tuple[str, ...] = PROGRAM_FOLDERS,
    mount_points: Callable[[Path], tuple[str, ...]] = lambda root: (),
    ended: Callable[[], bool],
    check_preparation: Callable[[], None] = lambda: None,
) -> Iterator[tuple[Reserved, ...]]:
    """Let the runners write-protect a ``.git`` or ``.alysis`` that does not exist yet.

    They mount what is there read-only. An empty folder takes an absent name
    for the length of the command. Removing it drops the mount of every
    command that relies on it, so it goes only once ``ended`` says that this
    one and all it started are gone, and no other holds it, in this engine or
    another one (a shared lock). Otherwise it stays, and the next command in
    the folder takes it over and removes it. Whatever got something in it
    meanwhile is the person's. Yields the folders with the descriptors that
    hold them: whoever inherits those holds them too.

    ``mount_points`` names further folders and files below a root that the
    runner protects. bwrap makes the absent ones in the project itself and
    leaves them there, so they are reserved in the same way. An empty folder
    holds the name of a file as well: Git passes it by, where it would add an
    empty file and stop at a device.
    """
    held: list[Reserved] = []
    try:
        for root in dict.fromkeys(Path(root) for root in roots):
            for name in dict.fromkeys((*names, *mount_points(root))):
                descriptor = _reserve(root / name, check_preparation, root=root)
                if descriptor is not None:
                    held.append((root / name, descriptor))
        yield tuple(held)
    finally:
        try:
            if held and ended():
                give_back(held)
        finally:
            for _, descriptor in held:
                os.close(descriptor)
