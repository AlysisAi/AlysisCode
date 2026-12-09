"""A Cloud server's owl computers: asked for from the Cloud service, and asleep between uses."""

import base64
import io
import json
import threading
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from alysis_code.bots.compute import (
    CommandReceipt,
    ComputeCreationRefused,
    ComputeError,
    ComputerIdentity,
    ComputerRef,
    ComputeStopped,
    ComputeUncertain,
)
from alysis_code.bots.desktop_linux import DesktopError
from alysis_code.owl_computer.cloud import CloudComputers, CloudService, cloud_spec
from alysis_code.owl_computer.host import OwlComputers
from alysis_code.owl_computer.service import read_bootstrap, serve
from tests._owl_computer_fakes import Guest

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
            return httpx.Response(
                404, json={"error": {"code": "missing", "message": "No such computer."}}
            )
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


def test_a_stopped_computer_sleeps_and_the_same_one_wakes(tmp_path):
    guest = Sleeper()
    computers = open_host(guest, tmp_path / "host")
    run(computers, "write notes.txt Γεια σου, κόσμε")
    computers.stop("owl")
    assert guest.states() == ["stopped"]
    assert computers.status("owl")["state"] == "off"
    assert run(computers, "cat notes.txt")["stdout"] == "Γεια σου, κόσμε"
    assert guest.created == ["owl"]
    computers.close()
    assert guest.states() == ["stopped"]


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
