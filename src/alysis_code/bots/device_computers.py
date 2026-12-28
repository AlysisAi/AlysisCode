"""One count of owls' private computers on this device, shared by every computer host on it.

Today's Owls (``alysis bots serve``) and New Owls (``alysis computer serve``) start owls' computers on the same device,
each within the device's budget (local_resources.py). Each counted only its own, so together they could start twice
what the device has room for. The app names one small file for both (``ALYSIS_DEVICE_COMPUTERS``): each host writes
there how many computers it holds whenever that changes, and starts one more only while the device's total stays within
its budget. A host that ended without saying so stops counting once its process is gone.

The file is a count, not a lock on any computer: a host that cannot read or write it says so in its diagnostics and
keeps to its own budget, as before.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from ..atomic_io import replace_file
from ..process_basics import pid_alive

ENV = "ALYSIS_DEVICE_COMPUTERS"
MAX_HOSTS = 64

if os.name == "nt":  # pragma: no cover - exercised on Windows
    import msvcrt
else:
    import fcntl


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    lock = path.with_name(f"{path.name}.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+b") as handle:
        if os.name == "nt":  # pragma: no cover - exercised on Windows
            # Windows locks a byte even past the end of the file, so the lock file stays empty: writing a first byte
            # into a new one would collide with a host that already holds that byte, and fail.
            handle.seek(0)
            # LK_LOCK retries for about ten seconds before it gives up with OSError.
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class DeviceComputers:
    """This host's line in the device's count, and the others' as their processes still run."""

    def __init__(
        self, path: Path, *, pid: int | None = None, alive: Callable[[object], bool] = pid_alive
    ):
        if not path.is_absolute():
            raise ValueError("The device's computer count needs an absolute path.")
        self.path = path
        self.pid = os.getpid() if pid is None else pid
        self.key = f"{self.pid}-{uuid4().hex[:12]}"
        self._alive = alive
        self._published: int | None = None

    @classmethod
    def from_environment(cls, environ=None) -> DeviceComputers | None:
        value = str((os.environ if environ is None else environ).get(ENV) or "").strip()
        if not value or not Path(value).is_absolute():
            return None
        return cls(Path(value))

    def _read(self) -> dict[str, dict[str, int]]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        hosts = value.get("hosts") if isinstance(value, dict) else None
        if not isinstance(hosts, dict):
            return {}
        out = {}
        for key, entry in list(hosts.items())[:MAX_HOSTS]:
            if not isinstance(entry, dict):
                continue
            pid, computers = entry.get("pid"), entry.get("computers")
            if type(pid) is int and type(computers) is int and computers > 0 and self._alive(pid):
                out[str(key)] = {"pid": pid, "computers": computers}
        return out

    def _write(self, hosts: dict[str, dict[str, int]]) -> None:
        temporary = self.path.with_name(f"{self.path.name}.{self.pid}.tmp")
        temporary.write_text(json.dumps({"version": 1, "hosts": hosts}), encoding="utf-8")
        replace_file(temporary, self.path)

    def others(self) -> int:
        """Computers the device's other hosts hold now."""
        with _locked(self.path):
            return sum(entry["computers"] for key, entry in self._read().items() if key != self.key)

    def admit(self, own: int, limit: int) -> bool:
        """One more computer for this host, while it holds ``own``: written down at once when the device has room."""
        with _locked(self.path):
            hosts = self._read()
            others = sum(entry["computers"] for key, entry in hosts.items() if key != self.key)
            if own + 1 + others > limit:
                self._write(hosts)
                return False
            hosts[self.key] = {"pid": self.pid, "computers": own + 1}
            self._write(hosts)
            self._published = own + 1
            return True

    def publish(self, own: int) -> None:
        """What this host holds now; nothing is written when that is what the file says already."""
        if own == self._published:
            return
        with _locked(self.path):
            hosts = self._read()
            if own > 0:
                hosts[self.key] = {"pid": self.pid, "computers": own}
            else:
                hosts.pop(self.key, None)
            self._write(hosts)
            self._published = own
