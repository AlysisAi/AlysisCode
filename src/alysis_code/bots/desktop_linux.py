"""Offline desktop child for the qualified local Linux lab.

The parent owns credentials and authorization. This executor receives neither.
It is a process/mount/network boundary inside the disposable lab, not a claim of
production tenant isolation. A trusted Cloud bridge may supply its owned display,
a launcher request directory and its package-index guard (package_access.py); it
never mounts a host home or service socket. Standalone local desktops stay
offline. Runtime tool admission is separate.
"""

from __future__ import annotations

import json
import os
import platform
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

from ..cancellation import CooperativeCancellationError
from .computer_locale import locale_environment, time_zone_environment
from .screen_channel import capture as capture_screen

MAX_REPLY_BYTES = 4 * 1024 * 1024
MAX_REQUEST_BYTES = 4 * 1024 * 1024
# Captured from the trusted controller installation, never supplied by a Bot.
PYTHON = sys.executable
# The list of certificate authorities the computer's own pip checks a package index against:
# Debian's pip reads it at this path, and OpenSSL's default file links to it. A shell with a
# package-index guard gets this one file, read-only, or pip stops before it connects.
SYSTEM_CA_FILE = Path("/etc/ssl/certs/ca-certificates.crt")


def runtime_paths() -> tuple[Path, ...]:
    """Expose installed code, never a Python prefix's unrelated config files."""
    prefix = Path(sys.prefix).absolute()
    if sys.prefix == sys.base_prefix or prefix.resolve() in {
        Path("/"),
        Path("/tmp"),
        Path.home().resolve(),
    }:
        raise DesktopError("Private computers require a dedicated managed Python environment.")
    paths = [prefix]
    for base in {Path(sys.base_prefix), Path(sys.base_exec_prefix)}:
        paths.extend(base / name for name in ("bin", "lib", "lib64"))
    result = []
    for path in paths:
        if path.exists() and not any(
            path == Path(base) or Path(base) in path.parents
            for base in ("/usr", "/bin", "/lib", "/lib64")
        ):
            if path not in result:
                result.append(path)
    return tuple(result)


def available() -> bool:
    """Qualify the actual local namespace and display, without a model call."""
    if platform.system() != "Linux" or any(
        not Path("/usr/bin", name).is_file()
        for name in ("bwrap", "Xvfb", "xdotool", "xclip", "openbox")
    ):
        return False
    with tempfile.TemporaryDirectory(prefix="alysis-computer-probe-") as directory:
        try:
            desktop = OfflineLinuxDesktop("setup", Path(directory))
        except DesktopStartupCleanupError:
            raise
        except (DesktopError, OSError):
            return False
        desktop.close()
        return True


# What the person's keyboard does beyond the first images' (human_input.py): keys held with a click
# or the wheel, and several presses in one event.
HUMAN_KEYS = "human_keys"


def declared_features(features) -> frozenset[str]:
    """The feature words a desktop declared (an older one declares none)."""
    if not isinstance(features, list | tuple | set | frozenset):
        return frozenset()
    return frozenset(item for item in features if isinstance(item, str) and len(item) <= 64)


class DesktopError(RuntimeError):
    # True when its words are the computer's own fixed text (desktop_worker.py), which a host
    # may show as the reason; never for text that could quote what the computer read.
    fixed_reason = False


class DesktopCapacityBusy(DesktopError):
    """Definite capacity refusal before any provider creation was dispatched."""


class DesktopNotSent(DesktopError):
    """Refused before any input reached the computer: the step aimed at an observation the
    computer no longer shows, or the screen changed where it acts. Nothing changed, so it may be
    tried again after a new look."""


class DesktopNotStarted(DesktopNotSent):
    """A computer whose desktop ended while it came up: nothing was opened on it yet, so the same
    computer may be asked to start it again."""


class ComputerActionUncertain(DesktopError):
    """An action may have run; end this task instead of offering a retry."""


class ComputerRefused(DesktopError):
    """The running computer's own complete answer that it did not take what it was asked, unlike
    a request it failed at midway or never answered (``ComputerActionUncertain``)."""


class ComputerReplyTooLarge(DesktopError):
    """A request that changes nothing ran, but its reply was too large to receive. The computer
    keeps working; ask for less (a page as text, a part of a file)."""


class DesktopStartupCleanupError(DesktopError):
    def __init__(self, executor):
        super().__init__("Offline computer startup cleanup is pending.")
        self.executor = executor


class OfflineLinuxDesktop:
    """One owned ephemeral computer; any uncertain transport failure retires it."""

    def __init__(
        self,
        owner: str,
        workspace: Path,
        *,
        cancel=lambda: False,
        shared_display=None,
        launchers=None,
        packages=None,
        language=None,
    ):
        if platform.system() != "Linux":
            raise DesktopError("The private desktop executor requires Linux.")
        if not owner or not workspace.is_dir() or workspace.is_symlink():
            raise ValueError("An owner and explicit workspace directory are required.")
        if shared_display is not None:
            if not isinstance(shared_display, str) or not re.fullmatch(
                r":[0-9]{1,5}", shared_display
            ):
                raise ValueError("An owned Cloud display is required.")
            display_socket = Path("/tmp/.X11-unix") / ("X" + shared_display[1:])
            if not display_socket.is_socket() or display_socket.stat().st_uid != os.getuid():
                raise ValueError("Cloud display socket ownership was not confirmed.")
            if launchers is None or not launchers.is_dir() or launchers.is_symlink():
                raise ValueError("A private Cloud launcher directory is required.")
        if packages is not None:
            # An owl computer's package-index guard (package_access.py): its socket and index
            # list, owned by this identity, are all that crosses into the networkless jail.
            from .package_access import INDEXES, SOCKET

            if (
                not isinstance(packages, Path)
                or packages.is_symlink()
                or not packages.is_dir()
                or packages.stat().st_uid != os.getuid()
                or packages.stat().st_mode & 0o077
                or not (packages / SOCKET).is_socket()
                or (packages / INDEXES).is_symlink()
                or not (packages / INDEXES).is_file()
            ):
                raise ValueError("The package-index guard directory was not confirmed.")
        self.shared_display, self.launchers = shared_display, launchers
        self.language = language
        self.packages = packages
        self.owner = owner
        self.session_id = uuid4().hex
        self.workspace = workspace.resolve(strict=True)
        self._lock = threading.RLock()
        self._view_lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        self._cleaned = False
        self._process = None
        self._buffer = b""
        # What the desktop declared it can do when it started (desktop_worker.ELEMENTS); none
        # for an older worker.
        self.desktop_features = frozenset()
        self._directory = tempfile.TemporaryDirectory(prefix="alysis-offline-computer-")
        root = Path(self._directory.name)
        (root / "screen").mkdir(mode=0o700)
        uid, gid = os.getuid(), os.getgid()
        (root / "passwd").write_text(f"user:x:{uid}:{gid}:user:/tmp/home:/bin/sh\n")
        (root / "group").write_text(f"user:x:{gid}:\n")
        try:
            self._process = subprocess.Popen(
                self.build_argv(root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.workspace,
                env={"PATH": "/usr/bin:/bin"},
                start_new_session=True,
                close_fds=True,
                bufsize=0,
            )
            self._handshake(cancel)
        except BaseException:
            try:
                self.close()
            except Exception:
                raise DesktopStartupCleanupError(self) from None
            raise

    def _handshake(self, cancel) -> None:
        """Wait for the desktop's readiness and record what it declares it can do."""
        ready = self._request("ping", {}, cancel=cancel, timeout=15)
        self.desktop_features = declared_features(ready.get("features"))

    def rfb(self, args):
        from .screen_channel import live

        if not self.alive():
            raise DesktopError("Computer stream is closed.")
        result = live(Path(self._directory.name) / "screen", self.session_id, args)
        if not self.alive():
            raise DesktopError("Computer stream revoked.")
        return result

    def human_input(self, event):
        return self._request("human_input", event, cancel=lambda: False, timeout=12)

    def build_argv(self, root: Path) -> list[str]:
        args = [
            "/usr/bin/bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--cap-drop",
            "ALL",
        ]
        # System roots and this Python installation only. Never mount sys.path, HOME, the
        # service database, config, API /proc, Docker socket or another display.
        for path in (
            "/usr",
            "/bin",
            "/lib",
            "/lib64",
            "/etc/fonts",
            "/etc/libreoffice",
            "/etc/chromium.d",
        ):
            if Path(path).exists():
                args.extend(["--ro-bind", path, path])
        args.extend(
            [
                "--ro-bind",
                str(Path(__file__).with_name("desktop_worker.py")),
                "/opt/desktop_worker.py",
                "--ro-bind",
                str(Path(__file__).with_name("screen_channel.py")),
                "/opt/screen_channel.py",
                "--ro-bind",
                str(Path(__file__).with_name("human_input.py")),
                "/opt/human_input.py",
                "--ro-bind",
                str(Path(__file__).with_name("desktop_rfb.py")),
                "/opt/desktop_rfb.py",
                "--ro-bind",
                str(Path(__file__).with_name("desktop_accessibility.py")),
                "/opt/desktop_accessibility.py",
                "--bind",
                str(root / "screen"),
                "/run/alysis-screen",
                "--bind",
                str(self.workspace),
                "/workspace",
                "--dir",
                "/etc",
                "--ro-bind",
                str(root / "passwd"),
                "/etc/passwd",
                "--ro-bind",
                str(root / "group"),
                "/etc/group",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--tmpfs",
                "/tmp",
                "--dir",
                "/tmp/home",
                "--chdir",
                "/workspace",
                "--setenv",
                "PATH",
                f"{Path(PYTHON).parent}:/usr/bin:/bin",
                "--setenv",
                "HOME",
                "/tmp/home",
                "--setenv",
                "LANG",
                "C.UTF-8",
            ]
        )
        for name, value in {
            **locale_environment(self.language),
            **time_zone_environment(),
        }.items():
            args.extend(["--setenv", name, value])
        if self.shared_display is not None:
            # Only this computer's X socket and launcher requests cross the jail.
            # The guest still cannot see the bridge, credentials or another VM.
            socket_path = "/tmp/.X11-unix/X" + self.shared_display[1:]
            args.extend(
                [
                    "--ro-bind",
                    socket_path,
                    socket_path,
                    "--bind",
                    str(self.launchers),
                    "/run/alysis-launchers",
                ]
            )
        if self.packages is not None:
            from .package_access import PACKAGES_IN_COMPUTER

            # Read-only: the shell can connect to the guard's socket, never replace it.
            args.extend(["--ro-bind", str(self.packages), PACKAGES_IN_COMPUTER])
            if SYSTEM_CA_FILE.is_file() and not SYSTEM_CA_FILE.is_symlink():
                args.extend(["--ro-bind", str(SYSTEM_CA_FILE), str(SYSTEM_CA_FILE)])
        paths = runtime_paths()
        # A bundled interpreter can itself live under /tmp. Mount it after the
        # private /tmp and seal its virtual ancestors, without exposing siblings.
        temporary_roots = sorted(
            {Path("/tmp") / path.parts[2] for path in paths if Path("/tmp") in path.parents}
        )
        if Path("/tmp/home") in temporary_roots:
            raise DesktopError("The Python installation overlaps the private computer's home.")
        for path in temporary_roots:
            args.extend(["--tmpfs", str(path)])
        for path in paths:
            args.extend(["--ro-bind", str(path), str(path)])
        for path in temporary_roots:
            args.extend(["--remount-ro", str(path)])
        args.extend(
            ["--remount-ro", "/", "--", PYTHON, "-I", "/opt/desktop_worker.py", self.session_id]
        )
        if self.shared_display is not None:
            args.append(self.shared_display)
        return args

    def alive(self) -> bool:
        return (
            not self._closed
            and not self._stop.is_set()
            and self._process is not None
            and self._process.poll() is None
        )

    def _request(self, operation: str, arguments: dict, *, cancel, timeout: float):
        with self._lock:
            if not self.alive():
                raise DesktopError("This computer is closed; create a fresh session.")
            request_id = uuid4().hex
            payload = (
                json.dumps(
                    {"id": request_id, "operation": operation, "arguments": arguments}
                ).encode()
                + b"\n"
            )
            if len(payload) > MAX_REQUEST_BYTES:
                raise ValueError("Computer request exceeds its byte allowance.")
            deadline = time.monotonic() + timeout
            try:
                if cancel() or self._stop.is_set():
                    raise CooperativeCancellationError("Computer operation cancelled.")
                descriptor = self._process.stdin.fileno()
                os.set_blocking(descriptor, False)
                offset = 0
                while offset < len(payload):
                    if cancel() or self._stop.is_set():
                        raise CooperativeCancellationError("Computer operation cancelled.")
                    if time.monotonic() >= deadline:
                        raise DesktopError("Computer request timed out; outcome may be uncertain.")
                    if select.select([], [descriptor], [], 0.05)[1]:
                        try:
                            offset += os.write(descriptor, payload[offset:])
                        except BlockingIOError:
                            pass
                while b"\n" not in self._buffer:
                    if cancel() or self._stop.is_set():
                        raise CooperativeCancellationError("Computer operation cancelled.")
                    if time.monotonic() >= deadline:
                        raise DesktopError(
                            "Computer operation timed out; outcome may be uncertain."
                        )
                    if select.select([self._process.stdout], [], [], 0.05)[0]:
                        chunk = os.read(self._process.stdout.fileno(), 65536)
                        if not chunk:
                            raise DesktopError("Computer disconnected; outcome may be uncertain.")
                        self._buffer += chunk
                        if len(self._buffer) > MAX_REPLY_BYTES:
                            raise DesktopError("Computer reply exceeded its byte allowance.")
                line, self._buffer = self._buffer.split(b"\n", 1)
                reply = json.loads(line)
                if not isinstance(reply, dict) or reply.get("id") != request_id:
                    raise DesktopError("Computer reply did not match the operation.")
                if not (
                    isinstance(reply.get("result"), dict) or isinstance(reply.get("error"), str)
                ):
                    raise DesktopError("Computer reply is invalid.")
            except BaseException:
                self.close()
                raise
            if reply.get("error"):
                # The worker returns fixed validation/error codes, not exception
                # strings containing filesystem contents or credentials.
                if reply.get("fatal"):
                    self.close()
                refused = (
                    # The worker refused before any input reached the desktop.
                    DesktopNotSent(str(reply["error"]))
                    if reply.get("error_type") == "DesktopNotSent"
                    else DesktopError(str(reply["error"]))
                )
                refused.fixed_reason = reply.get("fixed") is True
                raise refused
            return reply["result"]

    def call(self, owner: str, operation: str, arguments: dict, *, cancel=lambda: False):
        if owner != self.owner:
            raise DesktopError("This computer belongs to another owner.")
        if operation == "check_file":
            from .artifact_validation import await_check

            return await_check(
                lambda operation, **args: self._request(
                    operation, {**arguments, **args}, cancel=cancel, timeout=40
                )
            )
        if operation not in {
            "observe",
            "click",
            "type",
            "key",
            "scroll",
            "element",
            "pointer",
            "focus_window",
            "read_clipboard",
            "run",
            "launch",
            "command_start",
            "command_wait",
            "status",
            "stop_process",
            "write_file",
            "read_file",
            "check_file_start",
            "check_file_result",
        }:
            raise ValueError("Unsupported computer operation.")
        return self._request(operation, arguments, cancel=cancel, timeout=40)

    def capture(self) -> bytes:
        if not self._view_lock.acquire(blocking=False):
            raise BlockingIOError("Screen capture is already running.")
        try:
            if not self.alive():
                raise DesktopError("Computer screen is closed.")
            pixels = capture_screen(Path(self._directory.name) / "screen", self.session_id)
            if not self.alive():
                raise DesktopError("Computer screen was revoked.")
            return pixels
        finally:
            self._view_lock.release()

    def close(self) -> None:
        # Wake the operation holding the lock before waiting for its cleanup.
        self._stop.set()
        with self._lock:
            if self._cleaned:
                return
            self._closed = True
            process = self._process
            if process is not None:

                def signal_owned_group(signum):
                    try:
                        os.killpg(process.pid, signum)
                    except (ProcessLookupError, PermissionError):
                        # A child can exit between poll and killpg (macOS may
                        # report EPERM for its disappearing process group).
                        # Accept only a confirmed exit of our Popen child.
                        try:
                            process.wait(timeout=0.1)
                        except subprocess.TimeoutExpired:
                            raise DesktopError(
                                "Computer shutdown is not confirmed; cleanup must retry."
                            ) from None

                if process.poll() is None:
                    signal_owned_group(signal.SIGTERM)
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        signal_owned_group(signal.SIGKILL)
                        process.wait(timeout=3)
                for pipe in (process.stdin, process.stdout):
                    if pipe:
                        pipe.close()
            self._directory.cleanup()
            self._cleaned = True
