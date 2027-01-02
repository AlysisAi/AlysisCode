"""A Cloud server's owl computers: asked for from the Cloud service, and asleep between uses."""

import base64
import io
import json
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from alysis_code.bots.cloud_desktop import BROWSER_FEATURES, GUEST_PROBE, RESCUE_WORKSPACE
from alysis_code.bots.cloud_desktop_worker import root_for
from alysis_code.bots.compute import (
    CommandReceipt,
    ComputeCreationRefused,
    ComputeError,
    ComputerIdentity,
    ComputerRef,
    ComputeStopped,
    ComputeUncertain,
)
from alysis_code.bots.desktop_linux import DesktopError, DesktopNotSent
from alysis_code.owl_computer.cloud import CloudComputers, CloudService, cloud_spec
from alysis_code.owl_computer.host import OwlComputers
from alysis_code.owl_computer.service import read_bootstrap, serve
from alysis_code.owl_computer.work import DesktopWork
from tests._owl_computer_fakes import Guest

SOURCE = Path(__file__).resolve().parents[1] / "src"
TOKEN = "server-token-" + "a" * 32


class Service:
    """A stand-in for the Cloud service, at the other end of the wire."""

    def __init__(self):
        self.computers = {}
        self.requests = []
        self.files = {}
        self.refuse = None
        self.drop = False

    def provider(self, url="https://cloud.example"):
        return CloudComputers(CloudService(url, TOKEN), transport=httpx.MockTransport(self.handle))

    def answer(self, allocation):
        return httpx.Response(200, json=self.computers[allocation])

    def handle(self, request):
        self.requests.append(request)
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        if self.drop:
            raise httpx.ReadError("lost", request=request)
        if self.refuse is not None:
            status, error = self.refuse
            return httpx.Response(status, json={"error": error})
        _, version, kind, allocation, *rest = request.url.path.split("/")
        assert (version, kind) == ("v1", "computers")
        if request.method == "PUT" and not rest:
            body = json.loads(request.content)
            self.computers[allocation] = {
                "id": "computer-1",
                "bot_id": body["bot_id"],
                "state": "running",
                "raw_state": "Running",
            }
            return self.answer(allocation)
        if allocation not in self.computers:
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        if rest == ["files"]:
            path = parse_qs(request.url.query.decode())["path"][0]
            if request.method == "PUT":
                self.files[path] = request.read()
                return httpx.Response(204)
            return httpx.Response(200, stream=httpx.ByteStream(self.files[path]))
        if rest == ["run"]:
            argv = json.loads(request.content)["argv"]
            return httpx.Response(
                200, json={"exit_code": 0, "stdout": " ".join(argv), "stderr": ""}
            )
        if rest:
            self.computers[allocation]["state"] = {"start": "running", "stop": "stopped"}[rest[0]]
        elif request.method == "DELETE":
            del self.computers[allocation]
            return httpx.Response(404)
        return self.answer(allocation)


def identity(owl="κουκουβάγια"):
    return ComputerIdentity("local", owl, uuid4().hex)


def test_a_computer_is_made_found_put_to_sleep_woken_and_deleted_through_the_service():
    service = Service()
    provider = service.provider()
    owl = identity()
    assert provider.find(owl) is None
    ref = provider.create(owl, cloud_spec())
    made = json.loads(service.requests[-1].content)
    assert made["bot_id"] == "κουκουβάγια"
    # The service chooses the image, the place and the account: the server names none of them.
    assert set(made) == {"bot_id", "spec"}
    assert set(made["spec"]) == {"cpu", "memory_mib", "idle_seconds", "internet", "suspend_mode"}
    assert provider.find(owl) == ref
    assert provider.run(ref, ["echo", "Γεια 日本"]).stdout == "echo Γεια 日本"
    assert provider.stop(ref).state == "stopped"
    assert provider.start(ref).state == "running"
    provider.upload(ref, "/tmp/a", iter([b"one", b"two"]), size=6)
    assert b"".join(provider.download(ref, "/tmp/a", size=6)) == b"onetwo"
    assert provider.delete(ref).state == "missing"
    assert provider.status(ref).state == "missing"


def test_waking_a_computer_the_service_does_not_know_says_it_is_gone():
    service = Service()
    provider = service.provider()
    owl = identity()
    ref = provider.create(owl, cloud_spec())
    provider.stop(ref)
    del service.computers[owl.allocation_id]
    assert provider.start(ref).state == "missing"
    # Only the service's own word counts: a 404 from something on the way to it says nothing.
    service.refuse = (404, {"code": "elsewhere"})
    with pytest.raises(ComputeUncertain):
        provider.start(ref)
    # And nothing else it is asked to do turns into an answer.
    service.refuse = (404, {"code": "not_found"})
    with pytest.raises(ComputeUncertain):
        provider.run(ref, ["true"])


def test_a_start_answered_for_another_computer_is_not_taken_for_this_one():
    service = Service()
    provider = service.provider()
    owl = identity()
    ref = provider.create(owl, cloud_spec())
    provider.stop(ref)
    service.computers[owl.allocation_id]["id"] = "computer-2"
    with pytest.raises(ComputeUncertain, match="different computer"):
        provider.start(ref)


def test_a_refusal_before_anything_ran_is_told_apart_from_a_lost_answer():
    service = Service()
    provider = service.provider()
    owl = identity()
    service.refuse = (
        402,
        {
            "code": "cloud_credits_exhausted",
            "message": "No Cloud computer credits are left.",
            "dispatched": False,
        },
    )
    with pytest.raises(ComputeCreationRefused) as refused:
        provider.create(owl, cloud_spec())
    assert refused.value.code == "cloud_credits_exhausted"
    assert str(refused.value) == "No Cloud computer credits are left."
    service.refuse = None
    ref = provider.create(owl, cloud_spec())

    service.refuse = (409, {"code": "asleep", "message": "It sleeps.", "dispatched": False})
    with pytest.raises(ComputeStopped, match="It sleeps."):
        provider.run(ref, ["true"])
    service.refuse = (502, {"code": "unconfirmed", "message": "Not confirmed.", "dispatched": True})
    with pytest.raises(ComputeUncertain):
        provider.run(ref, ["true"])
    service.refuse = None
    service.drop = True
    with pytest.raises(ComputeUncertain):
        provider.run(ref, ["true"])
    with pytest.raises(ComputeUncertain):
        provider.create(identity(), cloud_spec())
    with pytest.raises(ComputeError) as read:
        provider.status(ref)
    assert not isinstance(read.value, ComputeUncertain)


def test_a_computer_of_another_owl_or_another_service_is_refused():
    service = Service()
    provider = service.provider()
    owl = identity()
    ref = provider.create(owl, cloud_spec())
    service.computers[owl.allocation_id]["bot_id"] = "another"
    with pytest.raises(ComputeError):
        provider.status(ref)
    with pytest.raises(ComputeError):
        service.provider("https://elsewhere.example").status(ref)
    with pytest.raises(ComputeError):
        provider.run(ComputerRef("other", provider.scope, "computer-1", owl), ["true"])


@pytest.mark.parametrize(
    "url",
    [
        "http://cloud.example",
        "https://user:secret@cloud.example",
        "https://cloud.example/path",
        "https://cloud.example?x=1",
        "ftp://cloud.example",
        "",
    ],
)
def test_the_servers_token_goes_only_to_an_https_service(url):
    with pytest.raises(ValueError):
        CloudService(url, TOKEN)
    assert TOKEN not in repr(CloudService("https://cloud.example", TOKEN))


def test_a_cloud_servers_host_needs_no_image_on_the_server(tmp_path):
    line = {
        "directory": str(tmp_path / "host"),
        "token": "t" * 40,
        "cloud": {"url": "https://cloud.example", "token": TOKEN},
    }
    bootstrap = read_bootstrap((json.dumps(line) + "\n").encode())
    assert bootstrap.bundle is None
    assert bootstrap.cloud == CloudService("https://cloud.example", TOKEN)
    for wrong in (
        {},
        {"url": "https://cloud.example"},
        {"url": "http://x.example", "token": TOKEN},
    ):
        with pytest.raises(ValueError):
            read_bootstrap((json.dumps({**line, "cloud": wrong}) + "\n").encode())
    with pytest.raises(ValueError):
        read_bootstrap(
            (json.dumps({k: v for k, v in line.items() if k != "cloud"}) + "\n").encode()
        )

    class Owner(io.BytesIO):
        gone = threading.Event()

        def read(self, size=-1):
            self.gone.wait(10)
            return b""

    out, ready, owner = io.StringIO(), threading.Event(), Owner((json.dumps(line) + "\n").encode())

    def local(*_):
        raise AssertionError("A Cloud server starts no computer of its own.")

    thread = threading.Thread(
        target=serve, args=(owner, out), kwargs={"provider_for": local, "ready": ready}
    )
    thread.start()
    assert ready.wait(10)
    owner.gone.set()
    thread.join(10)
    assert json.loads(out.getvalue())["type"] == "ready"


class Sleeper(Guest):
    """The stand-in computer where computers sleep with their memory, as the Cloud's do."""

    supports_memory_sleep = True
    find_is_complete = True

    def __init__(self):
        super().__init__()
        self.lose = None
        self.refuse_start = False

    def start(self, ref):
        self.allocations[ref.resource_id] = (ref, "running")
        return self.status(ref)

    def run(self, ref, argv, *, timeout):
        assert self.status(ref).state == "running"
        mode, session = argv[4], argv[5]
        if mode == "start_memory":
            ready = {"ready": True, "session": session, "uid": 1000, "memory_sleep": True}
            return CommandReceipt(1 if self.refuse_start else 0, json.dumps(ready), "")
        request = json.loads(base64.b64decode(argv[6]))
        if self.lose is not None and request["operation"] == self.lose:
            self.lose = None
            raise ComputeUncertain("lost")
        result = None
        if request["operation"] == "resume_memory":
            result = {"ready": True, "uid": 1000, "memory_sleep": True, "surface": "desktop"}
        elif request["operation"] == "workspace_checkpoint":
            archive = {k: v.decode() for k, v in sorted(self.workspaces[ref.resource_id].items())}
            result = self._stage(ref, json.dumps(archive).encode(), "export")
        if result is None:
            return super().run(ref, argv, timeout=timeout)
        reply = {"id": request["id"], "session": session, "result": result}
        return CommandReceipt(0, json.dumps(reply), "")

    def states(self):
        return sorted(state for _, state in self.allocations.values())


def open_host(guest, path):
    return OwlComputers(guest, path, idle_seconds=None, idle_check_seconds=None, spec=cloud_spec())


def run(computers, command, owl="owl"):
    return computers.call(owl, "computer_run", {"command": command, "timeout": 10})


def test_desktop_counts_only_active_tool_calls_and_no_double_charge_for_nested_input(tmp_path):
    now = [0]
    spans = []
    guest = Sleeper()
    guest.work = DesktopWork(lambda *span: spans.append(span), clock=lambda: now[0] * 1_000_000)
    computers = open_host(guest, tmp_path / "host")
    try:
        with guest.work.doing("owl"):
            now[0] = 1000  # provisioning
            guest.work.observed("owl", "one", True)
            now[0] = 1500
            with guest.work.doing("owl"):
                now[0] = 1600
            now[0] = 1825
        now[0] = 5000
        computers.status("owl")
        computers.frame("owl")
        now[0] = 6000
        before = guest.run

        def working(*args, **kwargs):
            now[0] += 20
            return before(*args, **kwargs)

        guest.run = working
        run(computers, "write notes.txt hello")
        done = now[0]
        assert done > 6000
        now[0] += 60000
        computers.status("owl")
    finally:
        computers.close()
        guest.work.close()
    assert spans == [("one", 1000, 1825), ("one", 6000, done)]


def test_a_step_refused_before_dispatch_adds_no_desktop_time(tmp_path, monkeypatch):
    now = [0]
    spans = []
    guest = Sleeper()
    guest.work = DesktopWork(lambda *span: spans.append(span), clock=lambda: now[0] * 1_000_000)
    computers = open_host(guest, tmp_path / "host")

    def refused(*args, **kwargs):
        now[0] += 350
        raise DesktopNotSent("stale frame")

    try:
        guest.work.observed("owl", "one", True)
        monkeypatch.setattr(computers.desktops, "call", refused)
        with pytest.raises(DesktopNotSent):
            run(computers, "echo hello")
    finally:
        computers.close()
        guest.work.close()
    assert spans == []


def test_desktop_never_retries_an_action_when_a_receipt_is_lost():
    now = [0]
    attempts = []

    def lost(*span):
        attempts.append(span)
        raise ComputeUncertain("lost")

    work = DesktopWork(lost, clock=lambda: now[0] * 1_000_000)
    work.observed("owl", "first", True)
    with work.doing("owl"):
        now[0] = 400
    with work.doing("owl"):
        now[0] = 800
        work.observed("owl", "first", False)
    work.close()
    assert attempts == [("first", 0, 400)] * 2


def test_a_stopped_computer_sleeps_and_the_same_one_wakes(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write notes.txt Γεια σου, κόσμε")
    computers.stop("owl")
    assert guest.states() == ["stopped"]
    assert computers.status("owl")["state"] == "asleep"
    assert run(computers, "cat notes.txt")["stdout"] == "Γεια σου, κόσμε"
    assert guest.created == ["owl"]
    computers.close()
    assert guest.states() == ["stopped"]


class Waits(Sleeper):
    """A computer that waits for long commands, and says so with each reply once its desktop runs,
    as the image's worker does. ``says`` None: an older image, which says nothing."""

    says = ("long_commands", "process_output")

    def __init__(self):
        super().__init__()
        self.desktop_runs = False
        self.operations = []

    def run(self, ref, argv, *, timeout):
        if argv[4] != "request":
            return super().run(ref, argv, timeout=timeout)
        request = json.loads(base64.b64decode(argv[-1]))
        operation, arguments = request["operation"], request["arguments"]
        if not operation.startswith("browser_"):
            self.operations.append(operation)
        if operation in {"observe", "run", "command_start"}:
            self.desktop_runs = True
        if operation == "command_start":
            self.commands.append((ref.identity.bot_id, arguments["command"]))
            result = {"running": False, "exit_code": 0, "stdout": "έτοιμο", "stderr": ""}
            reply = {"id": request["id"], "session": argv[5], "result": result}
        else:
            reply = json.loads(super().run(ref, argv, timeout=timeout).stdout)
        if self.desktop_runs and self.says is not None:
            reply["desktop_features"] = list(self.says)
        return CommandReceipt(0, json.dumps(reply), "")


def test_a_long_command_runs_as_the_first_thing_on_a_new_and_on_a_woken_computer(tmp_path):
    """The first command after each sleep was refused as an older computer's."""
    guest = Waits()
    computers = open_host(guest, tmp_path / "host")

    def long(computers):
        guest.operations.clear()
        return computers.run("owl", "render film.mp4", 240)

    assert long(computers)["stdout"] == "έτοιμο"
    assert guest.operations == ["observe", "command_start"]
    assert long(computers)["exit_code"] == 0 and guest.operations == ["command_start"]
    computers.stop("owl")
    # The answer that wakes it says what it can do: nothing more is asked.
    assert long(computers)["exit_code"] == 0
    assert guest.operations == ["resume_memory", "command_start"]
    computers.stop("owl")
    computers.close()
    reopened = open_host(guest, tmp_path / "host")
    assert long(reopened)["exit_code"] == 0
    assert guest.operations == ["resume_memory", "command_start"]
    reopened.close()


def test_a_short_command_never_asks_a_computer_what_it_can_do(tmp_path):
    guest = Waits()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "ls")
    assert guest.operations == ["run"]
    computers.close()


def test_an_older_computer_still_says_how_long_it_waits(tmp_path):
    guest = Waits()
    guest.says = None
    computers = open_host(guest, tmp_path / "host")
    for _ in range(2):
        with pytest.raises(DesktopError, match="waits at most 30 seconds"):
            computers.run("owl", "render film.mp4", 240)
    assert guest.commands == []
    computers.close()


def test_its_screen_is_asleep_only_once_it_has_run_and_stays_so_when_its_host_moves(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    assert computers.status("owl")["state"] == "off"
    run(computers, "write notes.txt 你好")
    computers.stop("owl")
    assert computers.status("owl")["state"] == "asleep"
    assert computers.status("another-owl")["state"] == "off"
    computers.close()
    # The server restarted or moved to a new copy: the computer still sleeps where it was.
    reopened = open_host(guest, tmp_path / "host")
    assert reopened.status("owl")["state"] == "asleep"
    assert run(reopened, "cat notes.txt")["stdout"] == "你好"
    assert reopened.status("owl")["state"] != "asleep"
    reopened.close()


def test_a_sleeping_computer_outlives_its_host(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write notes.txt first")
    computers.close()
    for word in ("second", "third"):
        computers = open_host(guest, tmp_path / "host")
        run(computers, f"write {word}.txt {word}")
        assert run(computers, "cat notes.txt")["stdout"] == "first"
        computers.close()
    assert guest.created == ["owl"]


def test_a_host_that_ended_unexpectedly_finds_its_owls_computer_as_it_was(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write unsaved.txt still here")
    # The host's process is ended: nothing was put to sleep, and its locks go with it.
    for computer, _ in computers.factory._instances.values():
        computer._stop.set()
        computer._lease.cleanup()
    reopened = open_host(guest, tmp_path / "host")
    assert run(reopened, "cat unsaved.txt")["stdout"] == "still here"
    assert guest.created == ["owl"]
    reopened.close()


def test_an_owl_whose_sleeping_computer_is_lost_starts_again_from_its_last_copy(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write kept.txt Ναι")
    computers.stop("owl")
    guest.allocations.clear()
    assert run(computers, "cat kept.txt")["stdout"] == "Ναι"
    assert guest.created == ["owl", "owl"]
    computers.close()


class Forgetful(Sleeper):
    """Its dispatcher, and with it everything open on it, can end while the machine lives on."""

    def __init__(self):
        super().__init__()
        self.dead = set()
        self.unreadable = False
        self.probe = {}

    def run(self, ref, argv, *, timeout):
        if ref.resource_id not in self.dead:
            return super().run(ref, argv, timeout=timeout)
        assert self.status(ref).state == "running"
        if argv[3] == GUEST_PROBE:
            return CommandReceipt(0, json.dumps({"bridges": 0, **self.probe}), "")
        if argv[3] == RESCUE_WORKSPACE and not self.unreadable:
            files = {k: v.decode() for k, v in sorted(self.workspaces[ref.resource_id].items())}
            staged = self._stage(ref, json.dumps(files).encode(), "export")
            return CommandReceipt(0, json.dumps(staged), "")
        return CommandReceipt(1, json.dumps({"error": "Computer bridge unavailable."}), "")


@pytest.mark.parametrize("unreadable", [False, True])
def test_an_owl_whose_computer_lost_its_memory_goes_on_from_its_files(tmp_path, unreadable):
    guest = Forgetful()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write kept.txt Ναι")
    computers.stop("owl")
    run(computers, "write newer.txt 新しい")
    guest.dead.update(guest.allocations)
    guest.unreadable = unreadable
    with pytest.raises(DesktopError):
        run(computers, "echo a step on the computer that just lost everything open on it")
    assert run(computers, "cat kept.txt")["stdout"] == "Ναι"
    # Its newest files too, unless the old computer can't give them any more.
    assert run(computers, "cat newer.txt")["stdout"] == ("" if unreadable else "新しい")
    assert guest.states() == ["missing", "running"]
    assert guest.created == ["owl", "owl"]
    computers.close()


@pytest.mark.skipif(sys.platform == "win32", reason="runs on the owl's Linux computer")
@pytest.mark.parametrize("older_image", [False, True])
def test_a_link_never_keeps_the_newest_files_on_a_computer_that_is_deleted(older_image):
    """The script itself, as the computer runs it: what an archive can't hold is left out."""
    session = uuid4().hex
    root = root_for(session)
    (root / "workspace" / "site").mkdir(parents=True)
    try:
        (root / "workspace" / "αναφορά.txt").write_text("新しい", encoding="utf-8")
        if not older_image:
            (root / "workspace" / "site" / "current").symlink_to("elsewhere")
        prelude = (
            f"import os, sys\nsys.path.insert(0, {str(SOURCE)!r})\nos.geteuid = lambda: 1000\n"
            "from alysis_code.bots import workspace_archive as archive\n"
            # A Mac's /tmp is a link, which an archive never follows. The owl's computer has none.
            "from alysis_code.bots import cloud_desktop_worker as worker\n"
            f"worker.root_for = lambda session: worker.Path({str(root.resolve())!r})\n"
            + ("del archive.save_workspace\n" if older_image else "")
        )
        done = subprocess.run(
            [sys.executable, "-I", "-c", prelude + RESCUE_WORKSPACE, session],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        receipt = json.loads(done.stdout)
        with tarfile.open(receipt["path"]) as saved:
            assert "αναφορά.txt" in {name.rpartition("/")[2] for name in saved.getnames()}
        assert receipt.get("left_out", {}).get("names") == (
            None if older_image else ["site/current"]
        )
    finally:
        shutil.rmtree(root)


def test_a_computer_whose_dispatcher_still_runs_is_never_replaced(tmp_path):
    """It only failed to answer this time: what is open on it is still there."""
    guest = Forgetful()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write kept.txt yes")
    computers.stop("owl")
    guest.dead.update(guest.allocations)
    guest.probe = {"bridges": 1}
    with pytest.raises(DesktopError):
        run(computers, "cat kept.txt")
    assert guest.states() == ["stopped"]
    guest.dead.clear()
    assert run(computers, "cat kept.txt")["stdout"] == "yes"
    assert guest.created == ["owl"]
    computers.close()


def test_a_lost_answer_or_a_stopped_turn_never_deletes_the_owls_computer(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write kept.txt yes")
    guest.lose = "run"
    with pytest.raises(DesktopError):
        run(computers, "write doubtful.txt maybe")
    assert guest.states() == ["stopped"]
    assert run(computers, "cat kept.txt")["stdout"] == "yes"
    computers.stop("owl", force=True)
    assert run(computers, "cat kept.txt")["stdout"] == "yes"
    assert guest.created == ["owl"]
    computers.close()


def test_a_deleted_owls_computer_is_deleted_awake_or_asleep(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write a.txt a", owl="awake")
    run(computers, "write a.txt a", owl="asleep")
    computers.stop("asleep")
    run(computers, "write a.txt a", owl="other")
    computers.delete("awake")
    computers.delete("asleep")
    assert guest.states() == ["missing", "missing", "running"]
    # An owl of the same name is a new owl: nothing of the old one comes back.
    assert run(computers, "cat a.txt", owl="asleep")["stdout"] == ""
    computers.close()


def test_a_computer_that_never_started_is_not_kept(tmp_path):
    guest = Sleeper()
    guest.refuse_start = True
    computers = open_host(guest, tmp_path / "host")
    with pytest.raises(DesktopError):
        run(computers, "echo hi")
    assert guest.states() == ["missing"]
    guest.refuse_start = False
    assert run(computers, "echo hi")["stdout"] == "echo hi"
    computers.close()


def test_only_computers_that_sleep_can_be_kept(tmp_path):
    from alysis_code.bots.cloud_desktop import CloudDesktopFactory
    from alysis_code.owl_computer.host import default_spec

    with pytest.raises(ValueError):
        CloudDesktopFactory(
            "local", Sleeper(), default_spec(), tmp_path / "leases", keep_computers=True
        )


def test_its_receipts_say_the_computer_sleeps_with_its_apps_and_pages_after_the_reply(tmp_path):
    computers = open_host(Sleeper(), tmp_path / "host")
    try:
        receipt = run(computers, "write notes.txt 你好")
        assert receipt["applications_retained_after_task"] is True
        assert "stays on after your reply" in receipt["lifetime"]
        assert "sleeps with its memory" in receipt["lifetime"]
        assert "Workspace files stay on this computer while it sleeps" in receipt["lifetime"]
        assert "Unsaved windows and running processes are not preserved" not in receipt["lifetime"]

        computers.factory.browser = lambda owl, cancel: SimpleNamespace(
            lifetime="Cloud browser closes at task completion."
        )
        browser = computers.browsers.factory("owl", lambda: False)
        assert "stays open after your reply" in browser.lifetime
        assert "kept while the computer sleeps" in browser.lifetime
    finally:
        computers.close()


class Browsing(Sleeper):
    """A sleeping computer whose browser says what it can do when it starts, as the computer
    image's does; like the image, it refuses to start a browser that is already running, and
    its image names the same abilities when a host asks it."""

    def __init__(self, declares):
        super().__init__()
        self.declares = declares
        self.browsers = set()
        self.asked = 0

    def run(self, ref, argv, *, timeout):
        if argv[1:] == ["-I", "-c", BROWSER_FEATURES]:
            self.asked += 1
            return CommandReceipt(0, json.dumps({"browser_features": self.declares}), "")
        receipt = super().run(ref, argv, timeout=timeout)
        if argv[4] == "request":
            request = json.loads(base64.b64decode(argv[6]))
            if request["operation"] == "browser_start":
                reply = json.loads(receipt.stdout)
                if ref.resource_id in self.browsers:
                    del reply["result"]
                    reply["error"] = "rejected"
                else:
                    self.browsers.add(ref.resource_id)
                    reply["result"]["features"] = self.declares
                return CommandReceipt(0, json.dumps(reply), "")
        return receipt


def browser_of(computers, owl="owl"):
    computer, _ = computers.factory._instances[owl]
    return computer.browser_features


ABILITIES = ["element_identity", "frame_snapshots", "κάτι-νέο"]


def test_an_owls_woken_computer_has_the_browser_it_went_to_sleep_with(tmp_path):
    guest = Browsing(ABILITIES)
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write notes.txt Καλημέρα")
    assert browser_of(computers) == frozenset(ABILITIES)
    computers.close()
    assert guest.states() == ["stopped"]
    # The server restarted or moved to a new copy, and the owl's computer wakes for its next
    # step: its browser kept running, and it can do there what it could before.
    reopened = open_host(guest, tmp_path / "host")
    assert run(reopened, "cat notes.txt")["stdout"] == "Καλημέρα"
    assert browser_of(reopened) == frozenset(ABILITIES)
    assert len(guest.browsers) == 1 and guest.asked == 0
    reopened.close()


def test_a_host_that_ended_unexpectedly_finds_its_owls_browser_as_it_was(tmp_path):
    guest = Browsing(ABILITIES)
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write unsaved.txt 还在这里")
    for computer, _ in computers.factory._instances.values():
        computer._stop.set()
        computer._lease.cleanup()
    # Nothing was put to sleep: the browser still runs, and is not started a second time.
    reopened = open_host(guest, tmp_path / "host")
    assert run(reopened, "cat unsaved.txt")["stdout"] == "还在这里"
    assert browser_of(reopened) == frozenset(ABILITIES)
    reopened.close()


def test_a_computer_asleep_since_an_earlier_server_is_asked_what_its_browser_can_do(tmp_path):
    guest = Browsing(ABILITIES)
    computers = open_host(guest, tmp_path / "host")
    run(computers, "echo first")
    ((computer, _),) = computers.factory._instances.values()
    computers.close()
    # Its record as a server wrote it before it kept what the browser declared.
    record = json.loads(computer._record.read_text())
    assert record.pop("browser_features") == sorted(ABILITIES) and record["browser_started"]
    computer._record.write_text(json.dumps(record))
    reopened = open_host(guest, tmp_path / "host")
    run(reopened, "echo second")
    assert browser_of(reopened) == frozenset(ABILITIES) and guest.asked == 1
    reopened.close()
    # Asked once: the servers after this one read it from the computer's record.
    later = open_host(guest, tmp_path / "host")
    run(later, "echo third")
    assert browser_of(later) == frozenset(ABILITIES) and guest.asked == 1
    later.close()
