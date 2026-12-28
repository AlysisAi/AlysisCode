"""``alysis computer serve``: the computer host, started and owned by one owl host process.

The owner writes one JSON line to the host's stdin (``bootstrap``), with its private token and
where the computers live. The host answers with one JSON line on stdout: ``ready`` with its
loopback address, or ``error`` with a code the owner explains in the person's language. It
runs until its stdin closes: a host cannot outlive the process that owns it, and its computers
end with it (on Windows they are tied to the host's session with the computer service).
"""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ..bots.computer_locale import time_zone_name
from .api import PROTOCOL, ComputerHostServer
from .cloud import CloudComputers, CloudService, cloud_spec
from .host import DEFAULT_IDLE_SECONDS, OwlComputers
from .one_host import only_host
from .start_failure import start_failure_code

MAX_BOOTSTRAP_BYTES = 16 * 1024
# The person's time zone, as an IANA name, from the owner's environment rather than the bootstrap:
# an engine from before it ignores the variable, where an unknown bootstrap field is refused.
TIME_ZONE_ENV = "ALYSIS_TIME_ZONE"
FIELDS = {"directory", "token", "bundle", "resources", "idle_seconds", "language", "cloud"}


@dataclass(frozen=True)
class Bootstrap:
    directory: Path
    token: str
    # The computer image on this device; none on a Cloud server, whose computers are the service's.
    bundle: Path | None
    resources: object
    idle_seconds: int | None
    language: str | None
    cloud: CloudService | None = None


def read_bootstrap(line: bytes) -> Bootstrap:
    if len(line) > MAX_BOOTSTRAP_BYTES or not line.endswith(b"\n"):
        raise ValueError("Invalid computer host bootstrap.")
    value = json.loads(line)
    if not isinstance(value, dict) or set(value) - FIELDS:
        raise ValueError("Invalid computer host bootstrap.")
    directory = Path(value.get("directory") or "")
    cloud = CloudService.parse(value["cloud"]) if value.get("cloud") is not None else None
    bundle = Path(value.get("bundle") or "")
    if not directory.is_absolute() or directory.is_symlink():
        raise ValueError("An owned absolute data directory is required.")
    if cloud is None and not bundle.is_absolute():
        raise ValueError("A trusted absolute computer image folder is required.")
    token = value.get("token")
    if not isinstance(token, str) or len(token) < 32:
        raise ValueError("A host token of at least 32 characters is required.")
    idle = value.get("idle_seconds", DEFAULT_IDLE_SECONDS)
    # None: the owner stops idle computers itself.
    if idle is not None and (type(idle) is not int or not 0 <= idle <= 24 * 3600):
        raise ValueError("Idle time must be a whole number of seconds up to a day, or none.")
    language = value.get("language")
    if language is not None and (not isinstance(language, str) or len(language) > 35):
        raise ValueError("Invalid language.")
    return Bootstrap(
        directory,
        token,
        bundle if cloud is None else None,
        value.get("resources"),
        idle,
        language,
        cloud,
    )


def local_provider(bundle: Path, directory: Path):
    """This device's own VM driver: Hyper-V on Windows, Apple Virtualization on macOS."""
    if sys.platform == "win32":
        from ..bots.local_hcs import WindowsVmComputers as LocalComputers
    else:
        from ..bots.local_vm import LocalVmComputers as LocalComputers
    return LocalComputers(bundle, directory / "computers")


def serve(
    stdin=None,
    stdout=None,
    *,
    provider_for: Callable[[Path, Path], object] = local_provider,
    ready: threading.Event | None = None,
) -> None:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout
    announced = False

    def announce(payload: dict) -> None:
        nonlocal announced
        stdout.write(json.dumps(payload) + "\n")
        stdout.flush()
        announced = True

    computers = server = thread = None
    folder = ExitStack()
    try:
        bootstrap = read_bootstrap(stdin.readline(MAX_BOOTSTRAP_BYTES + 1))
        bootstrap.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        # An earlier host of this folder may still be saving its owls' work.
        folder.enter_context(only_host(bootstrap.directory))
        from ..bots import diagnostics
        from ..bots.device_computers import DeviceComputers
        from ..bots.local_resources import LocalResources

        # What the computers report about their own failures stays in this folder, for support.
        diagnostics.configure(bootstrap.directory)

        if bootstrap.cloud is not None:
            # The computers are the Cloud service's: this server's own memory limits nothing.
            placed = {
                "provider": CloudComputers(bootstrap.cloud),
                "spec": cloud_spec(),
                "max_computers": None,
            }
        else:
            placed = {
                "provider": provider_for(bootstrap.bundle, bootstrap.directory),
                "max_computers": LocalResources.parse(bootstrap.resources).max_computers,
                "device": DeviceComputers.from_environment(),
            }
        computers = OwlComputers(
            directory=bootstrap.directory,
            idle_seconds=bootstrap.idle_seconds,
            language=bootstrap.language,
            # Checked as a name only: the computer checks its own time zone files.
            time_zone=time_zone_name(os.environ.get(TIME_ZONE_ENV), check_files=False),
            **placed,
        )
        server = ComputerHostServer(computers, bootstrap.token)
        thread = threading.Thread(
            target=server.serve_forever, name="alysis-computer-host", daemon=True
        )
        thread.start()
        announce({"type": "ready", "url": server.url, "protocol": PROTOCOL})
        if ready is not None:
            ready.set()
        # Until the owner goes away.
        while stdin.read(1):
            pass
    except Exception as error:
        if not announced:
            try:
                announce({"type": "error", "protocol": PROTOCOL, "code": start_failure_code(error)})
            except OSError:
                pass  # the owner went away; the exit status still says it failed
        raise
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        try:
            if computers is not None:
                computers.close()
        finally:
            folder.close()


def main() -> None:
    import logging

    logging.disable(logging.CRITICAL)
    try:
        serve()
    except (Exception, KeyboardInterrupt):
        raise SystemExit(1) from None
