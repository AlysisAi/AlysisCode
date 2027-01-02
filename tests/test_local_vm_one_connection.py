"""A Mac owl's computer takes one connection at a time: overlapping vsock connections wedge the
path into it for good (local_vm._Turns). Requests keep their order, a long step makes the next
one wait, and a request whose caller gives up while it waits is never sent."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code.bots import local_vm
from alysis_code.bots.compute import ComputeStopped
from alysis_code.cancellation import CooperativeCancellationError

pytestmark = pytest.mark.skipif(
    not hasattr(socket, "AF_UNIX"), reason="the way into a Mac owl's computer; Windows has its own"
)


class FakeGuest:
    """The image's bridge as the host sees it: length-prefixed JSON, one request a connection.
    It notes how many connections are open at once and what each one asked."""

    def __init__(self, path: Path):
        self.path = path
        self.open_now = 0
        self.most_at_once = 0
        self.asked: list[list[str]] = []
        self._lock = threading.Lock()
        self._listener = socket.socket(socket.AF_UNIX)
        self._listener.bind(str(path))
        self._listener.listen(64)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection):
        with connection:
            with self._lock:
                self.open_now += 1
                self.most_at_once = max(self.most_at_once, self.open_now)
            try:
                size = int.from_bytes(local_vm.read_exact(connection, 4), "big")
                request = json.loads(local_vm.read_exact(connection, size))
                argv = request["argv"]
                with self._lock:
                    self.asked.append(argv)
                # Each request takes the computer a moment, so requests that overlap are seen.
                time.sleep(float(argv[1]) if argv[0] == "sleep" else 0.01)
                reply = json.dumps(
                    {"ok": True, "result": {"exit_code": 0, "stdout": argv[-1], "stderr": ""}}
                ).encode()
            finally:
                # Done before its reply goes: the host opens its next connection only once it
                # has the reply, so one still closing here is never counted as an overlap.
                with self._lock:
                    self.open_now -= 1
            connection.sendall(len(reply).to_bytes(4, "big") + reply)

    def close(self):
        self._listener.close()


@pytest.fixture
def computers(tmp_path, monkeypatch):
    # The connection itself is what is tested; no Mac, image or VM is needed for it.
    # The path of a socket takes about a hundred signs, fewer than a test's own folder on a Mac.
    folder = tempfile.TemporaryDirectory()
    guest = FakeGuest(Path(folder.name) / "vm.sock")
    instance = object.__new__(local_vm.LocalVmComputers)
    instance._processes = {}
    instance._lock = threading.RLock()
    instance._turns = {}
    monkeypatch.setattr(instance, "_owned", lambda ref: tmp_path, raising=False)
    monkeypatch.setattr(instance, "_socket", lambda directory: guest.path, raising=False)
    monkeypatch.setattr(instance, "_space_stop", lambda resource_id: None, raising=False)
    yield instance, guest
    guest.close()
    folder.cleanup()


REF = SimpleNamespace(resource_id="computer-a")


def test_requests_that_come_at_once_reach_the_computer_one_at_a_time(computers):
    instance, guest = computers
    answers: dict[int, str] = {}

    def ask(number):
        answers[number] = instance.run(REF, ["echo", str(number)], timeout=10).stdout

    workers = [threading.Thread(target=ask, args=(number,)) for number in range(40)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=20)
    assert answers == {number: str(number) for number in range(40)}
    assert guest.most_at_once == 1


def test_a_long_step_makes_the_next_request_wait_and_order_is_kept(computers):
    instance, guest = computers
    long = threading.Thread(target=instance.run, args=(REF, ["sleep", "0.4", "long"]))
    long.start()
    while not guest.asked:
        time.sleep(0.01)
    started = time.monotonic()
    assert instance.run(REF, ["echo", "after"], timeout=5).stdout == "after"
    assert time.monotonic() - started >= 0.3
    long.join(timeout=5)
    assert [argv[-1] for argv in guest.asked] == ["long", "after"]
    assert guest.most_at_once == 1


def test_a_request_given_up_while_it_waits_is_never_sent_and_does_not_block_the_next(computers):
    instance, guest = computers
    long = threading.Thread(target=instance.run, args=(REF, ["sleep", "0.5", "long"]))
    long.start()
    while not guest.asked:
        time.sleep(0.01)
    given_up = threading.Event()
    threading.Timer(0.1, given_up.set).start()
    with pytest.raises(CooperativeCancellationError):
        instance.run(REF, ["echo", "never"], timeout=5, cancel=given_up.is_set)
    assert instance.run(REF, ["echo", "next"], timeout=5).stdout == "next"
    long.join(timeout=5)
    assert [argv[-1] for argv in guest.asked] == ["long", "next"]


def test_a_request_that_waited_for_a_computer_that_stopped_is_not_sent(computers):
    instance, guest = computers
    child = SimpleNamespace(stopped=False)
    child.poll = lambda: 0 if child.stopped else None
    instance._processes[REF.resource_id] = child
    long = threading.Thread(target=instance.run, args=(REF, ["sleep", "0.3", "long"]))
    long.start()
    while not guest.asked:
        time.sleep(0.01)
    child.stopped = True
    with pytest.raises(ComputeStopped):
        instance.run(REF, ["echo", "never"], timeout=5)
    long.join(timeout=5)
    assert [argv[-1] for argv in guest.asked] == ["long"]


def test_each_computer_has_its_own_turns(computers):
    instance, guest = computers
    other = SimpleNamespace(resource_id="computer-b")
    long = threading.Thread(target=instance.run, args=(REF, ["sleep", "0.5", "long"]))
    long.start()
    while not guest.asked:
        time.sleep(0.01)
    started = time.monotonic()
    assert instance.run(other, ["echo", "other"], timeout=5).stdout == "other"
    assert time.monotonic() - started < 0.4
    long.join(timeout=5)


def start_long(instance, guest):
    """A long step that holds the computer's connection while others line up behind it."""
    worker = threading.Thread(target=instance.run, args=(REF, ["sleep", "0.5", "long"]))
    worker.start()
    deadline = time.monotonic() + 5
    while not guest.asked:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    return worker


def queued(instance, argv, *, urgent):
    """A request that waits for its turn; returns once it is in line."""
    turns = instance._turns_of(REF.resource_id)
    before = sum(len(lane) for lane in turns._waiting.values())
    worker = threading.Thread(target=lambda: instance.run(REF, argv, timeout=10, urgent=urgent))
    worker.start()
    deadline = time.monotonic() + 5
    while sum(len(lane) for lane in turns._waiting.values()) == before:
        assert time.monotonic() < deadline
        time.sleep(0.005)
    return worker


def test_the_persons_input_goes_ahead_of_other_requests_that_wait(computers):
    instance, guest = computers
    workers = [start_long(instance, guest)]
    # A screen read asked first, then two of the person's keys: the keys go first.
    workers.append(queued(instance, ["echo", "screen"], urgent=False))
    workers.append(queued(instance, ["echo", "key 1"], urgent=True))
    workers.append(queued(instance, ["echo", "key 2"], urgent=True))
    for worker in workers:
        worker.join(timeout=10)
    assert [argv[-1] for argv in guest.asked] == ["long", "key 1", "key 2", "screen"]
    assert guest.most_at_once == 1


def test_a_long_burst_of_input_still_lets_the_screen_through(computers):
    instance, guest = computers
    workers = [start_long(instance, guest)]
    workers.append(queued(instance, ["echo", "screen"], urgent=False))
    for number in range(10):
        workers.append(queued(instance, ["echo", f"key {number}"], urgent=True))
    for worker in workers:
        worker.join(timeout=10)
    run = local_vm._Turns.URGENT_IN_A_ROW
    assert [argv[-1] for argv in guest.asked] == [
        "long",
        *(f"key {number}" for number in range(run)),
        "screen",
        *(f"key {number}" for number in range(run, 10)),
    ]


def test_only_the_persons_input_is_sent_as_urgent(tmp_path):
    import base64 as b64

    from alysis_code.owl_computer.host import OwlComputers
    from tests._owl_computer_fakes import Clock, Guest

    class TakesTurns(Guest):
        run_takes_turns = True

        def __init__(self):
            super().__init__()
            self.sent = []

        def run(self, ref, argv, *, timeout, cancel=None, urgent=False):
            if len(argv) > 5 and argv[4] == "request":
                operation = json.loads(b64.b64decode(argv[-1]))["operation"]
                self.sent.append((operation, urgent, cancel))
            return super().run(ref, argv, timeout=timeout)

    guest = TakesTurns()
    computers = OwlComputers(guest, tmp_path / "host", clock=Clock(), idle_check_seconds=None)
    try:
        computers.start("owl")
        computers.call("owl", "computer_observe", {})
        computers.take_control("owl")
        computers.human_input("owl", {"kind": "key", "keys": ["0x61"]})
        computers.give_back("owl")
    finally:
        computers.close()
    asked = {(operation, urgent) for operation, urgent, _ in guest.sent}
    assert ("human_input", True) in asked and ("observe", False) in asked
    assert all(urgent == (operation == "human_input") for operation, urgent, _ in guest.sent)
