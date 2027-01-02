from __future__ import annotations

import base64
import socket
import subprocess
import threading
import time

import pytest
from fastapi.testclient import TestClient

from alysis_code.bots.app import Settings, create_app
from alysis_code.bots.computer import ComputerViews
from alysis_code.bots.desktop_rfb import RfbSessions, validate


def packet(action="open", sequence=0, data=b"", client="a" * 32):
    return {
        "action": action,
        "sequence": sequence,
        "client_id": client,
        "data": base64.b64encode(data).decode(),
    }


@pytest.mark.parametrize(
    "change",
    [
        {"sequence": True},
        {"sequence": -1},
        {"client_id": "../display"},
        {"action": "input"},
        {"data": "%%%"},
        {"data": "A" * 43696},
        {"display": ":0"},
        {"data": "eA=="},
    ],
)
def test_stream_validation_is_bounded(change):
    with pytest.raises(ValueError):
        validate({**packet(), **change})


def test_private_stream_orders_bytes_and_never_opens_a_listener(monkeypatch):
    from alysis_code.bots import desktop_rfb

    actual_popen = subprocess.Popen

    def spawn(argv, **kwargs):
        assert argv[0] == "/usr/bin/x11vnc"
        assert all(
            flag in argv
            for flag in ("-inetd", "-noshm", "-viewonly", "-nosel", "-noclipboard", "-norc")
        )
        assert kwargs["stdin"] is kwargs["stdout"]
        assert kwargs["stdin"].family == socket.AF_UNIX
        # Real duplex pipe/process I/O; no X server is required for this transport test.
        import sys

        return actual_popen(
            [
                sys.executable,
                "-u",
                "-c",
                "import os; os.write(1,b'RFB 003.008\\n'); "
                "exec('while True:\\n data=os.read(0,32768)\\n if not data: break\\n os.write(1,data)')",
            ],
            **kwargs,
        )

    monkeypatch.setattr(desktop_rfb.subprocess, "Popen", spawn)
    streams = RfbSessions(":7", {"PATH": "/usr/bin:/bin"})
    try:
        first = streams.exchange(packet())
        greeting = base64.b64decode(first["data"])
        seq = 0
        while len(greeting) < 12 and seq < 5:
            seq += 1
            greeting += base64.b64decode(streams.exchange(packet("exchange", seq))["data"])
        assert greeting == b"RFB 003.008\n"
        seq += 1
        response = streams.exchange(packet("exchange", seq, b"\0binary\xff"))
        assert base64.b64decode(response["data"]) == b"\0binary\xff"
        process = streams.sessions["a" * 32].process
        with pytest.raises(ValueError, match="sequence"):
            streams.exchange(packet("exchange", seq, b"must-not-replay"))
        assert process.poll() is not None
        assert not streams.sessions
        with pytest.raises(ValueError, match="expired"):
            streams.exchange(packet("exchange", seq + 1))
    finally:
        streams.close()


def test_stream_is_owned_and_revoked_during_read():
    views = ComputerViews()
    entered, finish = threading.Event(), threading.Event()

    def read(args):
        entered.set()
        assert finish.wait(2)
        return {"data": "cHJpdmF0ZQ==", "sequence": 0}

    generation = views.bind("owner", "owl", capture=lambda: b"", alive=lambda: True, rfb=read)
    for owner, bot, session in [
        ("other", "owl", generation),
        ("owner", "other", generation),
        ("owner", "owl", "b" * 32),
    ]:
        with pytest.raises(ValueError):
            views.live_display(owner, bot, session, packet())
    result = []

    def run():
        try:
            result.append(views.live_display("owner", "owl", generation, packet()))
        except ValueError:
            result.append("revoked")

    worker = threading.Thread(target=run)
    worker.start()
    assert entered.wait(2)
    views.revoke("owner", "owl", generation)
    finish.set()
    worker.join(2)
    assert result == ["revoked"]


def test_viewer_write_reaches_guest_while_two_private_screen_bridges_are_reading(tmp_path):
    from uuid import uuid4

    from alysis_code.bots import screen_channel
    from alysis_code.bots.desktop_rfb import _Stream

    # Same two screen.sock hops as a Cloud Owl: bridge to desktop, then desktop to X11.
    guest_dir, bridge_dir = tmp_path / "guest", tmp_path / "bridge"
    guest_dir.mkdir()
    bridge_dir.mkdir()
    allocation = uuid4().hex
    guest_server = screen_channel.ScreenServer(guest_dir, allocation)
    bridge_server = screen_channel.ScreenServer(bridge_dir, allocation)
    rfb = RfbSessions(":7", {})
    local, guest = socket.socketpair()
    guest.settimeout(2)
    reading = threading.Event()
    release = threading.Event()
    settings = Settings(
        tmp_path / "service.db", "t" * 40, "test", "https://example.invalid", "test", max_calls=0
    )
    views = ComputerViews()

    class Process:
        def poll(self):
            return 0 if local.fileno() == -1 else None

    def desktop(request):
        if request["action"] == "open":
            with rfb.lock:
                rfb.sessions[request["client_id"]] = _Stream(local, Process())
            return {"sequence": 0, "duplex": True, "data": ""}
        if request["action"] == "read":
            reading.set()
            assert release.wait(3)
        return rfb.exchange(request)

    guest_server.bind_live(desktop)
    bridge_server.bind_live(lambda req: screen_channel.live(guest_dir, allocation, req))
    try:
        with TestClient(create_app(settings, computer_views=views)) as client:
            auth = {"Authorization": "Bearer " + settings.token}
            bot = client.post("/v1/bots", json={"name": "Relay test"}, headers=auth).json()["id"]
            session = views.bind(
                settings.owner,
                bot,
                capture=lambda: b"",
                alive=lambda: True,
                rfb=lambda req: screen_channel.live(bridge_dir, allocation, req),
            )
            with client.websocket_connect(
                f"/v1/bots/{bot}/computer/display/{session}", headers=auth
            ) as viewer:
                assert viewer.receive_bytes() == b""
                assert reading.wait(2)
                viewer.send_bytes(b"first")
                assert guest.recv(32) == b"first"
                viewer.send_bytes(b"second")
                assert guest.recv(32) == b"second"
                guest.sendall(b"updated pixels")
                release.set()
                assert viewer.receive_bytes() == b"updated pixels"
    finally:
        release.set()
        guest.close()
        bridge_server.close()
        guest_server.close()
        rfb.close()


def test_duplex_read_wakes_on_write_and_rejects_replayed_write(monkeypatch):
    from types import SimpleNamespace

    from alysis_code.bots import desktop_rfb

    rfb = RfbSessions(":7", {})
    local, guest = socket.socketpair()
    local.settimeout(1)
    peer = SimpleNamespace(poll=lambda: 0 if local.fileno() == -1 else None)
    rfb.sessions["a" * 32] = desktop_rfb._Stream(local, peer)
    waiting = threading.Event()
    original = desktop_rfb.select.select

    def select(read, write, error, timeout):
        if timeout:
            waiting.set()
            timeout = 2
        return original(read, write, error, timeout)

    monkeypatch.setattr(desktop_rfb.select, "select", select)
    from concurrent.futures import ThreadPoolExecutor

    try:
        with ThreadPoolExecutor() as pool:
            pending = pool.submit(rfb.exchange, packet("read", 1))
            assert waiting.wait(1)
            assert rfb.exchange(packet("write", 1, b"request"))["data"] == ""
            assert not pending.done()
            assert guest.recv(32) == b"request"
            guest.sendall(b"frame")
            assert base64.b64decode(pending.result(2)["data"]) == b"frame"
        with pytest.raises(ValueError, match="sequence"):
            rfb.exchange(packet("write", 1, b"request"))
        assert guest.recv(32) == b""
    finally:
        guest.close()
        rfb.close()


def quiet_stream(seconds):
    """A viewer's running stream that nothing asked for in this many seconds."""
    from types import SimpleNamespace

    from alysis_code.bots import desktop_rfb

    ours, _ = pair = socket.socketpair()
    process = SimpleNamespace(poll=lambda: 0 if ours.fileno() == -1 else None, pair=pair)
    process.terminate = process.wait = lambda **_: None
    return desktop_rfb._Stream(ours, process, touched=time.monotonic() - seconds)


def test_a_stream_outlives_the_longest_request_a_viewer_waits_behind_and_no_dead_viewer():
    """A Mac owl's computer takes one request at a time (local_vm._Turns): while an owl's step
    holds it, a watching viewer's next read waits, and its picture must still be there after."""
    from alysis_code.bots import desktop_rfb
    from alysis_code.bots.local_vm import LONGEST_REQUEST_SECONDS

    # The stream runs alone inside the computer, so it keeps its own copy of the limit.
    assert desktop_rfb.LINE_SECONDS == LONGEST_REQUEST_SECONDS
    streams = RfbSessions(":7", {})
    try:
        behind_a_step, gone = quiet_stream(LONGEST_REQUEST_SECONDS + 5), quiet_stream(600)
        with streams.lock:
            streams.sessions.update({"a" * 32: behind_a_step, "b" * 32: gone})
        deadline = time.monotonic() + 10
        while "b" * 32 in streams.sessions and time.monotonic() < deadline:
            time.sleep(0.05)
        assert list(streams.sessions) == ["a" * 32]
        behind_a_step.process.pair[1].sendall(b"pixels")
        assert base64.b64decode(streams.exchange(packet("read", 1))["data"]) == b"pixels"
    finally:
        streams.close()


def test_a_new_viewer_takes_the_place_of_one_that_is_gone_but_not_of_one_that_watches(
    monkeypatch,
):
    from types import SimpleNamespace

    from alysis_code.bots import desktop_rfb

    def spawn(argv, stdin, **_):
        process = SimpleNamespace(poll=lambda: None, held=stdin.dup())
        process.terminate = process.wait = lambda **_: None
        return process

    monkeypatch.setattr(desktop_rfb.subprocess, "Popen", spawn)
    streams = RfbSessions(":7", {})
    try:
        with streams.lock:
            streams.sessions.update({"a" * 32: quiet_stream(20), "b" * 32: quiet_stream(1)})
        streams.exchange(packet(client="c" * 32))
        assert set(streams.sessions) == {"b" * 32, "c" * 32}
        with pytest.raises(ValueError, match="busy"):
            streams.exchange(packet(client="d" * 32))
        assert set(streams.sessions) == {"b" * 32, "c" * 32}
    finally:
        streams.close()


def test_live_routes_authenticate_and_status_does_not_capture(tmp_path):
    settings = Settings(
        tmp_path / "bots.db", "t" * 40, "fixture", "https://example.invalid", "fixture", max_calls=0
    )
    views = ComputerViews()
    with TestClient(create_app(settings, computer_views=views)) as client:
        client.headers["Authorization"] = "Bearer " + settings.token
        bot = client.post("/v1/bots", json={"name": "Viewer", "purpose": "Test"}).json()["id"]

        def forbidden_capture():
            raise AssertionError("Status must not capture the desktop")

        generation = views.bind(
            settings.owner,
            bot,
            capture=forbidden_capture,
            alive=lambda: True,
            rfb=lambda args: {"sequence": args["sequence"], "data": ""},
        )
        path = f"/v1/bots/{bot}/computer"
        status = client.get(path + "/status")
        assert status.status_code == 200
        assert status.json()["live_display"] is True
        body = {"session_id": generation, "stream": packet()}
        assert client.post(path + "/live", json=body).json() == {"sequence": 0, "data": ""}
        assert client.post(path + "/live", json={**body, "session_id": "b" * 32}).status_code == 409
        malformed = client.post(
            path + "/live", json={**body, "stream": {"private": "private input"}}
        )
        assert malformed.status_code == 409 and "private input" not in malformed.text
        client.headers.clear()
        assert client.post(path + "/live", json=body).status_code == 401
        assert client.get(path + "/status").status_code == 401


def test_display_socket_pushes_without_round_trips_and_closes_on_revocation(tmp_path):
    from starlette.websockets import WebSocketDisconnect

    settings = Settings(
        tmp_path / "view.db", "t" * 40, "fixture", "https://example.invalid", "fixture", max_calls=0
    )
    views = ComputerViews()
    seen = []
    with TestClient(create_app(settings, computer_views=views)) as client:
        auth = {"Authorization": "Bearer " + settings.token}
        bot = client.post("/v1/bots", json={"name": "Viewer"}, headers=auth).json()["id"]

        def rfb(packet):
            seen.append(packet)
            if packet["action"] == "exchange":
                time.sleep(0.005)
            return {"sequence": packet["sequence"], "data": base64.b64encode(b"update").decode()}

        generation = views.bind(
            settings.owner, bot, capture=lambda: b"", alive=lambda: True, rfb=rfb
        )
        path = f"/v1/bots/{bot}/computer/display/{generation}"
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(path):
            pass
        with client.websocket_connect(path, headers=auth) as ws:
            assert ws.receive_bytes() == ws.receive_bytes() == b"update"
            ws.send_bytes(b"pixel format")
            while not any(entry["data"] for entry in seen):
                ws.receive_bytes()
            views.revoke(settings.owner, bot, generation)
            with pytest.raises(WebSocketDisconnect):
                while True:
                    ws.receive_bytes()
