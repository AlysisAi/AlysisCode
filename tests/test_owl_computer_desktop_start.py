"""An owl computer's desktop that ends while it comes up: why, what the host is told, and one more
start on the same computer. The display used to reset each time the check for the window manager
left it, and could cut that window manager off while it was still connecting."""

import base64
import ctypes
import ctypes.util
import io
import json
import os
import shutil
import socket
import struct
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_bots_cloud_desktop import Provider

from alysis_code.bots import cloud_desktop_worker as bridge
from alysis_code.bots import desktop_worker, diagnostics, linux_display
from alysis_code.bots.cloud_desktop import CloudDesktopFactory
from alysis_code.bots.compute import CommandReceipt, ComputerSpec
from alysis_code.bots.desktop_linux import (
    DesktopError,
    DesktopNotStarted,
    DesktopStartupCleanupError,
)
from alysis_code.ide.managed_browser import BrowserError

NOT_STARTED = {
    "error": "Computer operation rejected; inspect before retrying.",
    "error_type": "DesktopError",
    "error_class": "DesktopError",
    "fatal": False,
}


class StartingProvider(Provider):
    """Computers that answer each browser_start with the next of ``answers``; None is a success."""

    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers)
        self.starts = []

    def run(self, ref, argv, *, timeout):
        if argv[4] == "start":
            return super().run(ref, argv, timeout=timeout)
        request = json.loads(base64.b64decode(argv[-1]))
        reply = {key: request[key] for key in ("id", "session")}
        refusal = None
        if request["operation"] == "browser_start":
            self.starts.append((ref.resource_id, request["id"], request["arguments"]))
            refusal = self.answers.pop(0)
        reply.update(refusal or {"result": {"ready": True}, "desktop_features": ["windows"]})
        return CommandReceipt(0, json.dumps(reply), "")


def open_computer(provider, tmp_path):
    factory = CloudDesktopFactory(
        "owner", provider, ComputerSpec("image"), tmp_path / "ledger", browser_enabled=True
    )
    return factory("bot", tmp_path, cancel=lambda: False)


def test_a_computer_whose_desktop_did_not_come_up_starts_it_again(tmp_path):
    provider = StartingProvider(NOT_STARTED, None)
    surface = open_computer(provider, tmp_path)
    try:
        (computer, first, options), (again, second, same) = provider.starts
        assert computer == again and first != second and options == same
        assert surface.alive()
    finally:
        surface.close()


def test_a_desktop_lost_twice_is_reported_with_the_computers_reason(tmp_path):
    lost = {**NOT_STARTED, "error_detail": "Private window manager exited during startup."}
    provider = StartingProvider(lost, lost)
    with pytest.raises(DesktopNotStarted) as caught:
        open_computer(provider, tmp_path)
    assert len(provider.starts) == 2
    assert "(Private window manager exited during startup)" in str(caught.value)
    assert "Nothing ran on it." in str(caught.value)


@pytest.mark.parametrize(
    "refusal",
    [
        # Its desktop is up: what failed came after it.
        {**NOT_STARTED, "desktop_features": []},
        # It could not take the lost desktop down, so another beside it is no clean start.
        {**NOT_STARTED, "error_class": DesktopStartupCleanupError.__name__},
        {**NOT_STARTED, "error_type": "BrowserLaunchError", "error_class": "BrowserLaunchError"},
        {**NOT_STARTED, "error_type": "ValueError", "error_class": "ValueError"},
        # An image that does not name the class says nothing about its desktop either.
        {key: value for key, value in NOT_STARTED.items() if key != "error_class"},
        {**NOT_STARTED, "fatal": True},
    ],
)
def test_any_other_refusal_is_not_asked_again(tmp_path, refusal):
    provider = StartingProvider(refusal)
    with pytest.raises((BrowserError, DesktopError)) as caught:
        open_computer(provider, tmp_path)
    assert not isinstance(caught.value, DesktopNotStarted)
    assert len(provider.starts) == 1


def test_a_lost_desktop_stays_in_the_diagnostics_when_the_next_start_works(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        diagnostics, "record", lambda event, *a, **facts: seen.append((event, facts))
    )
    lost = {**NOT_STARTED, "error_detail": "Private display exited during startup."}
    open_computer(StartingProvider(lost, None), tmp_path).close()
    refused = [facts for event, facts in seen if event == "computer_operation_rejected"]
    assert [facts["detail"] for facts in refused] == ["Private display exited during startup."]


class Ended(BaseException):
    """Ends the bridge's loop, so its cleanup runs."""


def test_the_bridge_starts_a_lost_desktop_again_on_a_display_of_its_own(monkeypatch):
    displays, desktops = [], []

    class Display:
        def __init__(self):
            self.name, self.open = f":{len(displays) + 1}", True
            displays.append(self)

        def close(self):
            self.open = False

    class Desktop:
        desktop_features = frozenset({"windows"})

        def __init__(self, session, workspace, *, shared_display, **kwargs):
            desktops.append(shared_display)
            if len(desktops) == 1:
                lost = DesktopError("Private window manager exited during startup.")
                lost.fixed_reason = True
                raise lost

        def rfb(self, args):
            return {}

        def alive(self):
            return True

        def close(self):
            pass

    def browser(*args, **kwargs):
        raise Ended

    monkeypatch.setattr(linux_display, "PrivateLinuxDisplay", Display)
    monkeypatch.setattr(bridge, "OfflineLinuxDesktop", Desktop)
    monkeypatch.setattr("alysis_code.bots.cloud_browser_worker.BrowserBridge", browser)
    session = uuid4().hex
    root = bridge.root_for(session)

    def serve():
        try:
            bridge.serve(session)
        except Ended:
            pass

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    try:
        deadline = time.monotonic() + 5
        while not (root / "control.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.02)

        def start():
            request = {"id": uuid4().hex, "session": session, "operation": "browser_start"}
            return bridge.exchange(
                session, {**request, "arguments": {"preview_urls": []}}, timeout=5
            )

        reply = start()
        assert reply["error_class"] == "DesktopError" and reply["fatal"] is False
        assert reply["error_detail"] == "Private window manager exited during startup."
        assert "desktop_features" not in reply
        assert [display.open for display in displays] == [False]
        with pytest.raises(Exception, match="closed"):
            start()  # The fake browser ends the loop: the desktop before it came up.
        serving.join(timeout=5)
        assert desktops == [":1", ":2"] and not serving.is_alive()
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.parametrize(
    ("ended", "reason"),
    [
        ("openbox", "Private window manager exited during startup."),
        ("Xvfb", "Private display exited during startup."),
    ],
)
def test_a_desktop_that_ended_says_why_instead_of_dropping_the_line(monkeypatch, ended, reason):
    def start(argv, **kwargs):
        if "-displayfd" in argv:
            os.write(int(argv[argv.index("-displayfd") + 1]), b"7\n")
        return SimpleNamespace(poll=lambda: 1 if ended in " ".join(argv) else None)

    asked = json.dumps({"id": "first", "operation": "ping", "arguments": {}}).encode() + b"\n"
    answered = io.StringIO()
    monkeypatch.setattr(desktop_worker.subprocess, "Popen", start)
    monkeypatch.setitem(sys.modules, "desktop_rfb", SimpleNamespace(RfbSessions=None))
    monkeypatch.setitem(sys.modules, "screen_channel", SimpleNamespace(ScreenServer=None))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["desktop_worker.py", "session"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(asked)))
    monkeypatch.setattr(sys, "stdout", answered)
    desktop_worker.main()
    assert json.loads(answered.getvalue()) == {
        "id": "first",
        "error": reason,
        "fixed": True,
        "fatal": True,
    }


def test_a_display_that_ends_at_its_start_is_a_refusal_with_its_reason(monkeypatch):
    """Any other error would end the bridge, and with it the computer that can start another."""
    ended = SimpleNamespace(poll=lambda: 1)
    monkeypatch.setattr(linux_display.subprocess, "Popen", lambda argv, **kwargs: ended)
    with pytest.raises(DesktopError) as caught:
        linux_display.PrivateLinuxDisplay()
    reply = bridge.rejected_reply(caught.value, fatal=False)
    assert reply["error_class"] == "DesktopError"
    assert reply["error_detail"] == "Private display startup did not finish."


@pytest.mark.skipif(
    not os.path.exists("/usr/bin/Xvfb") or not ctypes.util.find_library("X11"),
    reason="needs an X server (Xvfb) and Xlib",
)
def test_a_program_still_connecting_keeps_its_display_when_the_only_other_one_leaves():
    x11 = ctypes.CDLL(ctypes.util.find_library("X11"))
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
    display = linux_display.PrivateLinuxDisplay()
    try:
        for _ in range(5):
            check = x11.XOpenDisplay(display.name.encode())
            assert check
            x11.XSync(check, 0)
            with socket.socket(socket.AF_UNIX) as window_manager:
                window_manager.settimeout(5)
                window_manager.connect("/tmp/.X11-unix/X" + display.name[1:])
                time.sleep(0.02)  # accepted, and not yet introduced
                x11.XCloseDisplay(check)
                time.sleep(0.02)
                window_manager.sendall(struct.pack("<BxHHHHxx", ord("l"), 11, 0, 0, 0))
                assert window_manager.recv(1) == b"\x01"
    finally:
        display.close()


def test_every_owl_display_outlives_its_first_clients(monkeypatch):
    """The other two displays start inside a jail or beside a browser: their command line."""
    from alysis_code.bots import browser_linux

    started = []

    def start(argv, **kwargs):
        started.append(argv)
        raise OSError("not in this test")

    monkeypatch.setattr(desktop_worker.subprocess, "Popen", start)
    with pytest.raises(OSError, match="not in this test"):
        desktop_worker.Computer()
    assert "-noreset" in started[0]
    with open(browser_linux.__file__, encoding="utf-8") as source:
        assert source.read().count('"-noreset"') == 1
