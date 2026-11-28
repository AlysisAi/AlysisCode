import base64
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_bots_cloud_desktop import Provider

from alysis_code.bots.cloud_desktop import CloudDesktopFactory
from alysis_code.bots.compute import (
    CommandReceipt,
    ComputerSpec,
    ComputeUncertain,
    validate_command,
)
from alysis_code.bots.desktop_linux import ComputerActionUncertain, DesktopError
from alysis_code.bots.private_input import PrivateInput, seal_input


def test_input_helper_reused_until_release_and_private_text_fits_one_packet(monkeypatch):
    from alysis_code.bots import human_input

    received = []
    event = {"kind": "text", "text": "🔒" * 8000}
    human_input.validate(event)

    starts = []
    parent = SimpleNamespace(
        settimeout=lambda seconds: None,
        sendall=received.append,
        recv=lambda length: b"1",
        close=lambda: None,
    )
    child = SimpleNamespace(close=lambda: None)

    def start(argv, **options):
        assert event["text"] not in str(argv)
        assert options["stdin"] is child and options["start_new_session"]
        starts.append(argv)
        return SimpleNamespace(wait=lambda timeout: 0)

    monkeypatch.setattr(human_input.subprocess, "Popen", start)
    monkeypatch.setattr(human_input.socket, "SOCK_SEQPACKET", 5, raising=False)
    monkeypatch.setattr(human_input.socket, "socketpair", lambda *_: (parent, child))
    human = human_input.HumanInput(":77")
    assert human(event) == {"dispatched": True}
    human({"kind": "key", "keys": ["Left"]})
    human({"kind": "release"})
    assert len(starts) == 1 and len(received[0]) < 65537
    assert json.loads(received[0]) == event
    human(event)
    human.close()
    assert len(starts) == 2


def test_private_input_roundtrip_rejects_replay_and_cross_session():
    session, request = uuid4().hex, uuid4().hex
    receiver = PrivateInput(session)
    event = {"surface": "browser", "event": {"kind": "text", "text": "Καλημέρα 東京"}}
    envelope = seal_input(receiver.public_key, session, request, 1, event)
    assert "Καλημέρα" not in json.dumps(envelope, ensure_ascii=False)
    with pytest.raises(ValueError, match="Private computer input rejected"):
        receiver.open(uuid4().hex, envelope)
    other = PrivateInput(uuid4().hex)
    with pytest.raises(ValueError, match="Private computer input rejected"):
        other.open(request, envelope)
    assert receiver.open(request, envelope) == event
    with pytest.raises(ValueError, match="Private computer input rejected"):
        receiver.open(request, envelope)


@pytest.mark.parametrize("change", ["ciphertext", "nonce", "sequence", "plaintext"])
def test_tampering_never_consumes_input_or_echoes_private_content(change):
    session, request = uuid4().hex, uuid4().hex
    receiver = PrivateInput(session)
    event = {"surface": "desktop", "event": {"kind": "text", "text": "private-canary"}}
    original = seal_input(receiver.public_key, session, request, 1, event)
    altered = dict(original)
    if change == "sequence":
        altered[change] = 2
    elif change == "plaintext":
        altered = event
    else:
        raw = bytearray(base64.b64decode(altered[change]))
        raw[-1] ^= 1
        altered[change] = base64.b64encode(raw).decode()
    with pytest.raises(ValueError) as error:
        receiver.open(request, altered)
    assert "canary" not in str(error.value)
    assert receiver.open(request, original) == event


class InputProvider(Provider):
    def __init__(self):
        super().__init__()
        self.receiver = None
        self.received = []

    def run(self, ref, argv, *, timeout):
        if argv[-2] == "start":
            self.receiver = PrivateInput(ref.identity.allocation_id)
            return super().run(ref, argv, timeout=timeout)
        request = json.loads(base64.b64decode(argv[-1]))
        validate_command(argv, timeout)
        self.actions.append(argv)
        result = {}
        if request["operation"] == "human_input_key":
            result = {"public_key": self.receiver.public_key}
        if request["operation"] == "human_input":
            self.received.append(self.receiver.open(request["id"], request["arguments"]))
            if self.mode == "lost-reply":
                raise ComputeUncertain("Lost input reply")
            result = {"dispatched": True}
        return CommandReceipt(
            0,
            json.dumps({"id": request["id"], "session": request["session"], "result": result}),
            "",
        )


@pytest.mark.parametrize("surface", ["browser", "desktop"])
def test_cloud_input_is_encrypted_before_operator_command_and_released_surface_is_fenced(
    tmp_path, surface
):
    provider = InputProvider()
    factory = CloudDesktopFactory(
        "owner", provider, ComputerSpec("image"), tmp_path, browser_enabled=True
    )
    browser = factory.browser("bot", lambda: False)
    desktop = factory("bot", tmp_path, cancel=lambda: False)
    selected = browser if surface == "browser" else desktop
    private_text = "🔒" * 8000  # Largest admitted text, including four-byte Unicode.
    try:
        assert selected.human_input({"kind": "text", "text": private_text}) == {"dispatched": True}
        # One Cloud desktop: Chrome runs on the shared display, and a person's
        # input follows the active display whichever handle sends it.
        assert provider.received == [
            {"surface": "browser", "event": {"kind": "text", "text": private_text}}
        ]
        assert private_text not in json.dumps(provider.actions, ensure_ascii=False)
        wire = json.loads(base64.b64decode(provider.actions[-1][-1]))
        assert "event" not in wire["arguments"]
        assert private_text not in json.dumps(wire, ensure_ascii=False)
        selected.finish()
        count = len(provider.actions)
        with pytest.raises(DesktopError, match="released"):
            selected.human_input({"kind": "click", "x": 1, "y": 1, "button": 1})
        assert len(provider.actions) == count
    finally:
        browser.close()
        desktop.close()


def test_click_can_finish_while_fallback_display_is_waiting_and_lost_frame_keeps_vm(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    provider = InputProvider()
    factory = CloudDesktopFactory("owner", provider, ComputerSpec("image"), tmp_path)
    desktop = factory("bot", tmp_path, cancel=lambda: False)
    started, release = Event(), Event()
    run = provider.run

    def slow_display(ref, argv, *, timeout):
        request = json.loads(base64.b64decode(argv[-1]))
        if request["operation"] == "rfb":
            started.set()
            assert release.wait(5)
            raise ComputeUncertain("Lost display receipt")
        return run(ref, argv, timeout=timeout)

    try:
        desktop.prepare_input()
        provider.run = slow_display
        with ThreadPoolExecutor(max_workers=2) as pool:
            frame = pool.submit(
                desktop.rfb, {"client_id": "a" * 32, "sequence": 0, "action": "open", "data": ""}
            )
            try:
                assert started.wait(2)
                click = pool.submit(
                    desktop.human_input, {"kind": "click", "x": 1, "y": 1, "button": 1}
                )
                assert click.result(timeout=2) == {"dispatched": True}
            finally:
                release.set()
            with pytest.raises(DesktopError):
                frame.result(timeout=2)
            assert desktop.alive() and len(provider.received) == 1
    finally:
        provider.run = run
        desktop.close()


def test_first_click_after_take_needs_only_the_gesture_even_without_a_stream(tmp_path):
    provider = InputProvider()
    factory = CloudDesktopFactory("owner", provider, ComputerSpec("image"), tmp_path)
    desktop = factory("bot", tmp_path, cancel=lambda: False)
    try:
        desktop.prepare_input()
        before = len(provider.actions)
        desktop.human_input({"kind": "click", "x": 1, "y": 1, "button": 1})
        assert len(provider.actions) == before + 1
        assert len(provider.received) == 1
    finally:
        desktop.close()


def test_lost_input_receipt_retires_computer_and_never_repeats_click(tmp_path):
    provider = InputProvider()
    factory = CloudDesktopFactory("owner", provider, ComputerSpec("image"), tmp_path)
    desktop = factory("bot", tmp_path, cancel=lambda: False)
    provider.mode = "lost-reply"
    with pytest.raises(ComputerActionUncertain):
        desktop.human_input({"kind": "click", "x": 1, "y": 1, "button": 1})
    assert len(provider.received) == 1
    assert provider.status(desktop.ref).state == "missing"
    with pytest.raises(DesktopError):
        desktop.human_input({"kind": "click", "x": 1, "y": 1, "button": 1})
    assert len(provider.received) == 1
    desktop.close()


def test_rejected_encoding_does_not_poison_the_next_private_input(tmp_path):
    provider = InputProvider()
    factory = CloudDesktopFactory("owner", provider, ComputerSpec("image"), tmp_path)
    desktop = factory("bot", tmp_path, cancel=lambda: False)
    try:
        with pytest.raises(ValueError, match="transport allowance"):
            desktop.human_input({"kind": "text", "text": "🔒" * 9000})
        assert provider.received == []
        assert desktop.human_input({"kind": "release"}) == {"dispatched": True}
        assert provider.received == [{"surface": "desktop", "event": {"kind": "release"}}]
    finally:
        desktop.close()
