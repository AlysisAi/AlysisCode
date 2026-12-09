"""One count of owls' computers per device, shared by today's Owls and New Owls (bots/device_computers.py).

Each host starts a computer only while the device's total stays within its budget; a host whose process ended stops
counting; a host that holds none is not listed. A factory with the count waits for room as it waits for its own.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

from alysis_code.bots.cloud_desktop import CloudDesktopFactory
from alysis_code.bots.compute import CommandReceipt, ComputerRef, ComputerSpec, ComputerStatus
from alysis_code.bots.device_computers import ENV, DeviceComputers

if os.name == "nt":
    import msvcrt
else:
    import fcntl


def hosts(path):
    return json.loads(path.read_text(encoding="utf-8"))["hosts"]


def test_two_hosts_share_one_budget(tmp_path):
    path = tmp_path / "owl-computers.json"
    today = DeviceComputers(path, pid=101, alive=lambda pid: True)
    new = DeviceComputers(path, pid=202, alive=lambda pid: True)
    assert today.admit(0, 2) is True
    assert new.admit(0, 2) is True
    # The device has room for two: a third, from either host, waits.
    assert today.admit(1, 2) is False
    assert new.admit(1, 2) is False
    assert today.others() == 1
    new.publish(0)
    assert today.admit(1, 2) is True
    assert {entry["pid"] for entry in hosts(path).values()} == {101}


def test_a_host_whose_process_ended_stops_counting(tmp_path):
    path = tmp_path / "owl-computers.json"
    running = {101, 202}
    today = DeviceComputers(path, pid=101, alive=lambda pid: pid in running)
    gone = DeviceComputers(path, pid=202, alive=lambda pid: pid in running)
    assert gone.admit(0, 2) and gone.admit(1, 2)
    assert today.admit(0, 2) is False
    running.discard(202)
    assert today.admit(0, 2) is True
    assert {entry["pid"] for entry in hosts(path).values()} == {101}


HOST = """
import sys, time
from pathlib import Path
from alysis_code.bots.device_computers import DeviceComputers
path, start, release = Path(sys.argv[1]), float(sys.argv[2]), Path(sys.argv[3])
while time.time() < start:
    time.sleep(0.001)
try:
    admitted = DeviceComputers(path).admit(0, 2)
except OSError as error:
    print("error", error, flush=True)
    raise SystemExit
print("admitted" if admitted else "full", flush=True)
while admitted and not release.exists():
    time.sleep(0.05)
"""


def test_hosts_that_start_at_once_on_a_new_device_get_exactly_its_room(tmp_path):
    # Separate processes, as today's Owls and New Owls are, all asking the first time the device is used.
    path, release = tmp_path / "owl-computers.json", tmp_path / "release"
    start = time.time() + 1.5
    hosts = [
        subprocess.Popen(
            [sys.executable, "-c", HOST, str(path), str(start), str(release)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    answers = [host.stdout.readline().strip() for host in hosts]
    release.touch()
    for host in hosts:
        host.wait(timeout=30)
    assert sorted(answers) == ["admitted"] * 2 + ["full"] * 6, answers
    # Their processes ended: the device has its whole room again.
    assert DeviceComputers(path, pid=1).others() == 0


def test_a_host_waits_for_one_that_holds_a_new_lock_file_instead_of_failing(tmp_path):
    # The first host to use the device holds the lock of a lock file that is still empty; the second asks meanwhile.
    path, release = tmp_path / "owl-computers.json", tmp_path / "release"
    with open(tmp_path / "owl-computers.json.lock", "a+b") as held:
        held.seek(0)
        if os.name == "nt":
            msvcrt.locking(held.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        second = subprocess.Popen(
            [sys.executable, "-c", HOST, str(path), "0", str(release)],
            stdout=subprocess.PIPE,
            text=True,
        )
        time.sleep(1.5)
        held.seek(0)
        if os.name == "nt":
            msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    answer = second.stdout.readline().strip()
    release.touch()
    second.wait(timeout=30)
    assert answer == "admitted"


def test_a_damaged_file_counts_as_empty_and_is_written_again(tmp_path):
    path = tmp_path / "owl-computers.json"
    path.write_text("{not json", encoding="utf-8")
    host = DeviceComputers(path, pid=101, alive=lambda pid: True)
    assert host.admit(0, 1) is True
    assert list(hosts(path).values()) == [{"pid": 101, "computers": 1}]


def test_only_an_absolute_path_from_the_app_turns_it_on(tmp_path):
    assert DeviceComputers.from_environment({}) is None
    assert DeviceComputers.from_environment({ENV: "relative/owl-computers.json"}) is None
    assert (
        DeviceComputers.from_environment({ENV: str(tmp_path / "c.json")}).path
        == tmp_path / "c.json"
    )


class Provider:
    scope = "synthetic-scope"
    find_is_complete = True

    def __init__(self):
        self.allocations = {}

    def find(self, identity):
        return next(
            (
                ref
                for ref, state in self.allocations.values()
                if ref.identity == identity and state != "missing"
            ),
            None,
        )

    def create(self, identity, spec):
        ref = ComputerRef("synthetic", self.scope, identity.allocation_id, identity)
        self.allocations[ref.resource_id] = (ref, "running")
        return ref

    def status(self, ref):
        state = self.allocations[ref.resource_id][1]
        return ComputerStatus(state, state)

    def stop(self, ref):
        self.allocations[ref.resource_id] = (ref, "stopped")
        return self.status(ref)

    def delete(self, ref):
        self.allocations[ref.resource_id] = (ref, "missing")
        return self.status(ref)

    def run(self, ref, argv, *, timeout):
        return CommandReceipt(0, json.dumps({"ready": True, "session": argv[-1], "uid": 1000}), "")


def test_a_factory_waits_while_another_host_holds_the_room_and_starts_once_it_is_freed(tmp_path):
    path = tmp_path / "owl-computers.json"
    other = DeviceComputers(path, pid=909, alive=lambda pid: True)
    assert other.admit(0, 1)
    factory = CloudDesktopFactory(
        "owner",
        Provider(),
        ComputerSpec("image"),
        tmp_path / "ledger",
        max_computers=1,
        wait_for_capacity=True,
        device=DeviceComputers(path, alive=lambda pid: True),
    )
    opened = []
    thread = threading.Thread(
        target=lambda: opened.append(factory("bot", tmp_path, cancel=lambda: False))
    )
    thread.start()
    thread.join(1.0)
    # Still waiting: the other host's computer fills the device's one place.
    assert thread.is_alive() and not opened
    other.publish(0)
    thread.join(10)
    assert opened, "it starts once the room is free"
    assert sum(entry["computers"] for entry in hosts(path).values()) == 1
    opened[0].close()
    for _ in range(50):
        if not hosts(path):
            break
        threading.Event().wait(0.1)
    assert hosts(path) == {}
