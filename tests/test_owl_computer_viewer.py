"""Watching an owl's computer, and the person's hands on it: the viewer's picture comes from the
computer's view-only stream, and its keys and pointer reach the computer only as checked human
input while the person holds control."""

import base64
import json
import os
import socket
import struct
import threading
import time
import urllib.request

import pytest

from alysis_code.owl_computer.api import ComputerHostServer
from alysis_code.owl_computer.host import (
    TYPING_DRAIN_SECONDS,
    ControlHeld,
    NotInControl,
    OwlComputers,
)
from alysis_code.owl_computer.viewer import InputQueue, RfbClient, accept_key
from tests._owl_computer_fakes import Clock, Guest

TOKEN = "t" * 40
HANDSHAKE = b"RFB 003.008\n" + bytes([1]) + bytes([1])


def key(down, keysym):
    return struct.pack("!BBxxI", 4, int(down), keysym)


def pointer(mask, x, y):
    return struct.pack("!BBHH", 5, mask, x, y)


def test_a_viewers_handshake_and_picture_requests_pass_and_its_hands_become_input_events():
    client = RfbClient()
    passed, events = client.feed(HANDSHAKE[:5])
    assert (passed, events) == (b"", [])
    set_encodings = struct.pack("!BxHii", 2, 2, 7, -223)
    update = struct.pack("!BBHHHH", 3, 1, 0, 0, 1280, 800)
    passed, events = client.feed(HANDSHAKE[5:] + set_encodings + update)
    assert passed == HANDSHAKE + set_encodings + update and events == []

    # Ctrl+A, then a Greek alpha from a Greek keyboard: X11 reads every keysym by number.
    passed, events = client.feed(
        key(True, 0xFFE3)
        + key(True, 0x61)
        + key(False, 0x61)
        + key(False, 0xFFE3)
        + key(True, 0x7E1)
        + key(False, 0x7E1)
    )
    assert passed == b""
    assert events == [
        {"kind": "key", "keys": ["0xffe3", "0x61"]},
        {"kind": "key", "keys": ["0x7e1"]},
    ]
    # RFB counts left, middle, right; the computer counts left, right, middle.
    _, events = client.feed(pointer(1, 10, 20) + pointer(4, 10, 20) + pointer(2, 10, 20))
    assert [event["buttons"] for event in events] == [1, 2, 4]
    _, events = client.feed(pointer(8, 5, 6) + pointer(0, 5, 6))
    assert events == [
        {"kind": "scroll", "x": 5, "y": 6, "ticks": -1},
        {"kind": "pointer", "x": 5, "y": 6, "buttons": 0},
        {"kind": "pointer", "x": 5, "y": 6, "buttons": 0},
    ]
    # The person's clipboard stays theirs.
    text = "Καλημέρα".encode("latin-1", "replace")
    passed, events = client.feed(struct.pack("!BxxxI", 6, len(text)) + text)
    assert (passed, events) == (b"", [])
    with pytest.raises(ValueError):
        client.feed(bytes([99, 0, 0, 0]))


def typed(*messages):
    client = RfbClient()
    client.feed(HANDSHAKE)
    _, events = client.feed(b"".join(messages))
    return [event["keys"] for event in events]


def tap(keysym):
    return key(True, keysym) + key(False, keysym)


def test_a_character_arrives_as_the_person_typed_it_whatever_their_keyboard_layout():
    shift, right_shift, control, altgr = 0xFFE1, 0xFFE2, 0xFFE3, 0xFE03
    # The viewer sends the character the person's layout made of the key. A German Shift+7 is
    # "/", a French Shift+& is "1" and Shift+; is ".": with Shift held on the computer's own
    # layout too they would come out as "?", "!" and ">".
    for character in (0x2F, 0x31, 0x2E):
        assert typed(key(True, shift), tap(character)) == [[f"0x{character:x}"]]
    # A German AltGr+Q is "@": the computer's layout has it elsewhere.
    assert typed(key(True, altgr), tap(0x40)) == [["0x40"]]
    # A capital keeps Shift, with the Shift key the person holds.
    assert typed(key(True, shift), tap(0x41)) == [["0xffe1", "0x41"]]
    assert typed(key(True, right_shift), tap(0x41)) == [["0xffe2", "0x41"]]
    # A capital typed with Caps Lock, or sent by the viewer's text box, comes with no Shift held:
    # a key that carries a capital alone (one the computer's layout lacks: Ä, a Greek or Cyrillic
    # capital) types the small letter unless Shift is held.
    for capital in (0xC4, 0x7C1, 0x6E1, 0x01000391):
        assert typed(tap(capital)) == [["0xffe1", f"0x{capital:x}"]]
    # Caps Lock with Shift types a small letter.
    assert typed(key(True, shift), tap(0x61), tap(0x7E1)) == [["0x61"], ["0x7e1"]]
    # In a combination a letter keeps Shift as the person holds it; another character does not.
    assert typed(key(True, control), key(True, shift), tap(0x54)) == [["0xffe3", "0xffe1", "0x54"]]
    assert typed(key(True, control), key(True, shift), tap(0x74)) == [["0xffe3", "0xffe1", "0x74"]]
    assert typed(key(True, control), tap(0x43)) == [["0xffe3", "0x43"]]
    assert typed(key(True, control), key(True, shift), tap(0x2F)) == [["0xffe3", "0x2f"]]
    # Keys that are not characters that show keep what the person holds: Shift+Tab, Shift+Left,
    # Shift+Space.
    for other in (0xFF09, 0xFF51, 0x20):
        assert typed(key(True, shift), tap(other)) == [["0xffe1", f"0x{other:x}"]]


def test_the_letters_counted_as_capital_and_small_are_x11s_own():
    import ctypes
    import ctypes.util

    from alysis_code.owl_computer.viewer import letter_case

    library = ctypes.util.find_library("X11")
    if library is None:
        pytest.skip("Xlib is not on this machine.")
    xlib = ctypes.CDLL(library)
    keysym_type = ctypes.c_ulong
    xlib.XConvertCase.argtypes = [keysym_type, ctypes.POINTER(keysym_type)] * 1 + [
        ctypes.POINTER(keysym_type)
    ]
    for keysym in range(0x20, 0x2100):
        lower, upper = keysym_type(), keysym_type()
        xlib.XConvertCase(keysym, ctypes.byref(lower), ctypes.byref(upper))
        expected = (
            "capital" if lower.value != keysym else "small" if upper.value != keysym else None
        )
        assert letter_case(keysym) == expected, hex(keysym)


def test_the_persons_input_keeps_its_order_and_only_waiting_moves_merge():
    sent, gate, taken = [], threading.Event(), threading.Event()

    def send(event):
        taken.set()
        gate.wait(5)
        sent.append(event)

    queue = InputQueue(send)
    queue.put({"kind": "pointer", "x": 1, "y": 1, "buttons": 0})
    assert taken.wait(5)
    for x in range(2, 6):
        queue.put({"kind": "pointer", "x": x, "y": 1, "buttons": 0})
    queue.put({"kind": "pointer", "x": 6, "y": 1, "buttons": 1})
    queue.put({"kind": "key", "keys": ["0x61"]})
    queue.put({"kind": "pointer", "x": 7, "y": 1, "buttons": 1})
    gate.set()
    queue.close({"kind": "release"})
    assert [(event["kind"], event.get("x"), event.get("buttons")) for event in sent] == [
        ("pointer", 1, 0),
        ("pointer", 5, 0),
        ("pointer", 6, 1),
        ("key", None, None),
        ("pointer", 7, 1),
        ("release", None, None),
    ]


def behind_a_slow_computer(events, *, fails=False):
    """What reaches a computer that is still busy with the first of ``events`` when the rest come."""
    taken, gate, sent = threading.Event(), threading.Event(), []

    def send(event):
        taken.set()
        assert gate.wait(10)
        if fails:
            raise ControlHeld("Control ended.")
        sent.append(event)

    queue = InputQueue(send)
    queue.put(events[0])
    assert taken.wait(5)
    rest = threading.Thread(target=lambda: [queue.put(event) for event in events[1:]], daemon=True)
    rest.start()
    rest.join(0.3)
    waited = rest.is_alive()
    gate.set()
    rest.join(10)
    assert not rest.is_alive()
    queue.close({"kind": "release"})
    return sent, waited


def at(x, buttons, **held):
    return {"kind": "pointer", "x": x, "y": 5, "buttons": buttons, **held}


@pytest.mark.parametrize("button", [1, 2, 4])
@pytest.mark.parametrize("held", [{}, {"keys": ["0xffe1"]}])
def test_a_drag_starts_and_ends_where_the_person_pressed_and_let_go(button, held):
    drag = [
        at(90, 0),
        at(100, button, **held),
        *(at(x, button, **held) for x in range(110, 201, 10)),
        at(200, 0),
        at(230, 0),
        at(240, 0),
        # A second button pressed while the first is held, and a drag with both.
        at(250, button),
        at(260, 7),
        at(270, 7),
        at(280, 7),
        at(280, 0),
    ]
    sent, _ = behind_a_slow_computer(drag)
    assert sent == [
        at(90, 0),
        at(100, button, **held),
        at(200, button, **held),
        at(200, 0),
        at(240, 0),
        at(250, button),
        at(260, 7),
        at(280, 7),
        at(280, 0),
        {"kind": "release"},
    ]


def test_more_input_than_may_wait_arrives_whole_and_in_order():
    clicks = [at(x % 900, x % 2) for x in range(3 * InputQueue.LIMIT)]
    sent, waited = behind_a_slow_computer(clicks)
    assert waited
    assert sent == [*clicks, {"kind": "release"}]

    text = "Ένα μακρύ κείμενο, 長い文章 " * 1500
    keys = [{"kind": "key", "keys": [f"0x{0x01000000 | ord(letter):x}"]} for letter in text]
    sent, waited = behind_a_slow_computer(keys)
    assert waited
    presses = [
        press
        for event in sent[:-1]
        for press in (event["presses"] if event["kind"] == "presses" else [event["keys"]])
    ]
    assert presses == [event["keys"] for event in keys]


def test_input_that_waits_for_room_is_let_go_when_control_ends():
    sent, waited = behind_a_slow_computer(
        [at(x % 900, x % 2) for x in range(2 * InputQueue.LIMIT)], fails=True
    )
    assert waited
    assert sent == []


def cut(text):
    data = text.encode("latin-1")
    return struct.pack("!BxxxI", 6, len(data)) + data


def test_the_persons_paste_brings_their_own_text_and_nothing_else_does():
    client = RfbClient()
    client.feed(HANDSHAKE)
    press_v = key(True, 0xFFE3) + key(True, 0x76) + key(False, 0x76) + key(False, 0xFFE3)
    # The app sends the person's clipboard and presses Ctrl+V: their text is what is pasted.
    _, events = client.feed(cut("Contraseña: s3crét\nfin") + press_v)
    assert events == [{"kind": "text", "text": "Contraseña: s3crét\nfin"}]
    # A Ctrl+V with no text before it pastes what the computer's own clipboard holds.
    _, events = client.feed(press_v)
    assert events == [{"kind": "key", "keys": ["0xffe3", "0x76"]}]
    # Text that was not pasted right away does not turn up with a later paste.
    _, events = client.feed(cut("éarlier") + key(True, 0x61) + press_v)
    assert [event["kind"] for event in events] == ["key", "key"]
    # A long text goes whole, in parts the computer's input takes.
    long = "ä" * 20_000
    _, events = client.feed(cut(long) + press_v)
    assert [event["kind"] for event in events] == ["text"] * 3
    assert "".join(event["text"] for event in events) == long


def test_keys_held_with_a_click_or_the_wheel_go_with_it():
    client = RfbClient()
    client.feed(HANDSHAKE)
    _, events = client.feed(
        key(True, 0xFFE3)
        + pointer(0, 5, 6)
        + pointer(1, 5, 6)
        + pointer(0, 5, 6)
        + pointer(8, 5, 6)
    )
    assert events[1] == {"kind": "pointer", "x": 5, "y": 6, "buttons": 1, "keys": ["0xffe3"]}
    assert events[3] == {"kind": "scroll", "x": 5, "y": 6, "ticks": -1, "keys": ["0xffe3"]}
    assert "keys" not in events[0] and "keys" not in events[2]
    _, events = client.feed(key(False, 0xFFE3) + pointer(1, 5, 6))
    assert events == [{"kind": "pointer", "x": 5, "y": 6, "buttons": 1}]


def test_a_text_sent_as_keys_arrives_whole_however_slow_the_computer_is():
    sent, gate, taken = [], threading.Event(), threading.Event()

    def send(event):
        taken.set()
        gate.wait(5)
        sent.append(event)

    queue = InputQueue(send)
    text = "Καλημέρα κόσμε " * 200
    for character in text:
        queue.put({"kind": "key", "keys": [f"0x{0x01000000 | ord(character):x}"]})
        taken.wait(5)
    gate.set()
    queue.close({"kind": "release"})
    assert sent[-1] == {"kind": "release"}
    presses = [
        keys
        for event in sent[:-1]
        for keys in (event["presses"] if event["kind"] == "presses" else [event["keys"]])
    ]
    assert "".join(chr(int(keys[0], 16) & 0xFFFFFF) for keys in presses) == text


def test_a_gesture_the_computer_did_not_take_ends_the_input_and_says_so():
    sent, lost = [], []

    def send(event):
        if event["keys"] == ["0x62"]:
            raise RuntimeError("not taken")
        sent.append(event)

    queue = InputQueue(send, lost=lambda: lost.append(True))
    queue.put({"kind": "key", "keys": ["0x61"]})
    assert wait_for(lambda: sent)
    queue.put({"kind": "key", "keys": ["0x62"]})
    assert wait_for(lambda: lost)
    # Nothing typed after the lost key lands, so no text arrives with a letter missing.
    queue.put({"kind": "key", "keys": ["0x63"]})
    queue.close({"kind": "release"})
    assert sent == [{"kind": "key", "keys": ["0x61"]}] and lost == [True]


def test_what_was_put_can_be_waited_for_and_what_still_waits_can_be_given_up():
    sent, gate, lost = [], threading.Event(), []

    def send(event):
        gate.wait(5)
        sent.append(event)

    queue = InputQueue(send, lost=lambda: lost.append(True))
    for keysym in ("0x61", "0x62", "0x63"):
        queue.put({"kind": "key", "keys": [keysym]})
    assert queue.drain(0.2) is False  # the computer has not taken them yet
    gate.set()
    assert queue.drain(5) is True
    assert [keys for event in sent for keys in event.get("presses", [event.get("keys")])] == [
        ["0x61"],
        ["0x62"],
        ["0x63"],
    ]
    gate.clear()
    queue.put({"kind": "key", "keys": ["0x64"]})
    queue.put({"kind": "key", "keys": ["0x65"]})
    queue.abandon()
    gate.set()
    assert queue.drain(5) is True and lost == [True]
    assert len(sent) <= 4  # at most the key already on its way; nothing after it


@pytest.fixture
def api(tmp_path):
    guest = Guest()
    computers = OwlComputers(guest, tmp_path / "host", clock=Clock(), idle_check_seconds=None)
    server = ComputerHostServer(computers, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield guest, computers, server
    server.shutdown()
    server.server_close()
    computers.close()


def post(server, path, body):
    request = urllib.request.Request(
        server.url + path, data=json.dumps(body).encode(), method="POST"
    )
    request.add_header("Authorization", f"Bearer {TOKEN}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


class Viewer:
    """A browser's end of the viewer's WebSocket: masked frames, as RFC 6455 requires."""

    def __init__(self, url, path):
        host, port = url.removeprefix("http://").split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            head += self.sock.recv(1)
        self.status = int(head.split(b" ")[1])
        if self.status == 101:
            assert f"Sec-WebSocket-Accept: {accept_key(key)}".encode() in head

    def send(self, data):
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(struct.pack("!BB", 0x82, 0x80 | len(data)) + mask + masked)

    def receive(self, size):
        data = b""
        while len(data) < size:
            head = self.sock.recv(2)
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self.sock.recv(2))[0]
            payload = b""
            while len(payload) < length:
                payload += self.sock.recv(length - len(payload))
            data += payload
        return data


def watching(server):
    """A viewer of the owl's computer with its picture on."""
    _, body = post(server, "/v1/owls/owl/viewers", {})
    viewer = Viewer(server.url, body["path"])
    viewer.receive(12)
    viewer.send(HANDSHAKE[:12])
    viewer.receive(2)
    viewer.send(HANDSHAKE[12:])
    viewer.receive(4 + 24 + 3)
    return viewer


def wait_for(check, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return check()


@pytest.mark.parametrize("duplex", [True, False], ids=["duplex stream", "exchange stream"])
def test_a_viewer_watches_and_its_hands_reach_the_computer_only_while_the_person_holds_it(
    api, duplex
):
    guest, computers, server = api
    guest.duplex_stream = duplex
    computers.start("owl")
    status, body = post(server, "/v1/owls/owl/viewers", {})
    assert status == 200 and body["path"].startswith("/v1/viewer/")
    viewer = Viewer(server.url, body["path"])
    assert viewer.status == 101
    assert viewer.receive(12) == b"RFB 003.008\n"
    viewer.send(HANDSHAKE[:12])
    assert viewer.receive(2) == bytes([1, 1])
    viewer.send(HANDSHAKE[12:])
    assert viewer.receive(4 + 24 + 3)[-3:] == b"owl"

    # Watching only: the viewer's hands go nowhere.
    viewer.send(pointer(1, 100, 200) + key(True, 0x61))
    time.sleep(0.3)
    assert guest.inputs == []
    status, body = post(server, "/v1/owls/owl/input", {"event": {"kind": "release"}})
    assert status == 409 and body["error"]["code"] == "not_in_control"

    status, body = post(server, "/v1/owls/owl/control", {"held": True})
    assert status == 200 and body["control"] == "person"
    with pytest.raises(ControlHeld):
        computers.call("owl", "computer_observe", {})
    viewer.send(pointer(1, 100, 200) + pointer(0, 100, 200) + key(True, 0x7E1))
    assert wait_for(lambda: len(guest.inputs) >= 3)
    assert [event for _, event in guest.inputs][:3] == [
        {"kind": "pointer", "x": 100, "y": 200, "buttons": 1},
        {"kind": "pointer", "x": 100, "y": 200, "buttons": 0},
        {"kind": "key", "keys": ["0x7e1"]},
    ]
    # Nothing but the handshake reached the computer's stream: its RFB input is never used.
    (stream,) = guest.viewers.values()
    assert bytes(stream["received"]) == HANDSHAKE

    status, body = post(server, "/v1/owls/owl/control", {"held": False})
    assert status == 200 and body["control"] == "owl"
    assert guest.inputs[-1][1] == {"kind": "release"}
    computers.call("owl", "computer_observe", {})
    viewer.sock.close()


def test_a_viewer_whose_key_the_computer_refused_disconnects_instead_of_typing_on(api):
    guest, computers, server = api
    computers.start("owl")
    _, body = post(server, "/v1/owls/owl/viewers", {})
    viewer = Viewer(server.url, body["path"])
    viewer.receive(12)
    viewer.send(HANDSHAKE[:12])
    viewer.receive(2)
    viewer.send(HANDSHAKE[12:])
    viewer.receive(4 + 24 + 3)
    post(server, "/v1/owls/owl/control", {"held": True})
    guest.inputs_taken_before_refusal = 1
    viewer.send(key(True, 0x61))
    assert wait_for(lambda: len(guest.inputs) == 1)
    viewer.send(key(True, 0x62))
    # The viewer is closed (status 1011), so the person sees it disconnected.
    head = viewer.sock.recv(2)
    assert head[0] & 0x0F == 0x8
    assert struct.unpack("!H", viewer.sock.recv(head[1] & 0x7F)[:2])[0] == 1011
    guest.inputs_taken_before_refusal = None
    try:
        viewer.send(key(True, 0x63))
    except OSError:
        pass
    time.sleep(0.3)
    assert [event for _, event in guest.inputs] == [{"kind": "key", "keys": ["0x61"]}]
    # The computer itself goes on: a new viewer's keys land.
    _, body = post(server, "/v1/owls/owl/viewers", {})
    again = Viewer(server.url, body["path"])
    again.receive(12)
    again.send(HANDSHAKE[:12])
    again.receive(2)
    again.send(HANDSHAKE[12:])
    again.receive(4 + 24 + 3)
    again.send(key(True, 0x64))
    assert wait_for(lambda: len(guest.inputs) == 2)
    assert guest.inputs[-1][1] == {"kind": "key", "keys": ["0x64"]}
    viewer.sock.close()
    again.sock.close()


@pytest.mark.parametrize(
    "answer",
    [
        {"result": {"dispatched": True, "taken": False}},
        {"error": "Computer operation rejected.", "error_type": "ValueError", "fatal": False},
    ],
    ids=["says-nothing-took-it", "older-image-refuses-it"],
)
def test_a_paste_with_no_text_field_open_leaves_the_viewer_as_it_is(api, answer):
    guest, computers, server = api
    computers.start("owl")
    viewer = watching(server)
    post(server, "/v1/owls/owl/control", {"held": True})
    press_v = key(True, 0xFFE3) + key(True, 0x76) + key(False, 0x76) + key(False, 0xFFE3)
    guest.paste_answer = answer
    viewer.send(cut("Größe 5") + press_v)
    assert wait_for(lambda: guest.inputs)
    # The person clicks into a field and pastes again: the same viewer goes on.
    guest.paste_answer = None
    viewer.send(pointer(1, 5, 6) + pointer(0, 5, 6))
    viewer.send(cut("again") + press_v)
    assert wait_for(lambda: guest.inputs[-1][1] == {"kind": "text", "text": "again"})
    viewer.sock.settimeout(0.3)
    with pytest.raises(TimeoutError):
        viewer.sock.recv(1)
    viewer.sock.close()


@pytest.mark.parametrize(
    "answer",
    [
        {},  # neither a result nor a refusal
        {"error": "Computer operation rejected.", "error_type": "InputUnconfirmed", "fatal": False},
        {"error": "Computer operation rejected.", "error_type": "TimeoutError", "fatal": False},
    ],
    ids=["no-answer", "read-in-part", "older-image-waited-in-vain"],
)
def test_a_paste_nobody_knows_the_end_of_still_ends_the_viewer(api, answer):
    guest, computers, server = api
    computers.start("owl")
    viewer = watching(server)
    post(server, "/v1/owls/owl/control", {"held": True})
    guest.paste_answer = answer
    viewer.send(cut("text") + key(True, 0xFFE3) + key(True, 0x76))
    head = viewer.sock.recv(2)
    assert head[0] & 0x0F == 0x8
    status = struct.unpack("!H", viewer.sock.recv(head[1] & 0x7F)[:2])[0]
    # A computer that gave no answer is stopped, so its picture may be what ends first (1001).
    assert status == 1011 or (status == 1001 and not answer)
    viewer.sock.close()


def test_the_rest_of_a_long_paste_does_not_follow_a_part_nothing_took():
    client, sent, untaken = RfbClient(), [], {1}
    client.feed(HANDSHAKE)
    press_v = key(True, 0xFFE3) + key(True, 0x76) + key(False, 0x76) + key(False, 0xFFE3)
    _, long = client.feed(cut("a" * 8000 + "b" * 8000 + "c" * 8000 + "d") + press_v)
    _, after = client.feed(cut("next") + press_v + key(True, 0x61))
    gate = threading.Event()

    def send(event):
        gate.wait(5)
        sent.append(event)
        return len(sent) - 1 not in untaken

    queue = InputQueue(send)
    for event in long + after:
        queue.put(event)
    gate.set()
    assert queue.drain(5) is True
    # A field that opens meanwhile never gets the text with its middle missing; the next paste
    # and what is typed after it are new.
    assert [event.get("text", "")[:1] for event in sent[:2]] == ["a", "b"]
    assert sent[2:] == [{"kind": "text", "text": "next"}, {"kind": "key", "keys": ["0x61"]}]
    assert all(set(event) == {"kind", "text"} for event in sent[:3])
    queue.close()


def test_keys_typed_before_giving_control_back_land_before_the_owl_has_it_again(api):
    guest, computers, server = api
    computers.start("owl")
    _, body = post(server, "/v1/owls/owl/viewers", {})
    viewer = Viewer(server.url, body["path"])
    viewer.receive(12)
    viewer.send(HANDSHAKE[:12])
    viewer.receive(2)
    viewer.send(HANDSHAKE[12:])
    viewer.receive(4 + 24 + 3)
    post(server, "/v1/owls/owl/control", {"held": True})
    # An image that types one key per request, slower than the person types: the last keys
    # still wait for the computer when the person gives control back.
    guest.input_seconds = 0.2
    typed = [0x50, 0x61, 0x73, 0x73, 0x2D, 0x31, 0x39, 0x21]  # "Pass-19!"
    viewer.send(key(True, typed[0]) + key(False, typed[0]))
    assert wait_for(lambda: guest.inputs)
    for keysym in typed[1:]:
        viewer.send(key(True, keysym) + key(False, keysym))
    time.sleep(0.05)
    status, body = post(server, "/v1/owls/owl/control", {"held": False})
    assert status == 200 and body["control"] == "owl"
    events = [event for _, event in guest.inputs]
    presses = [keys for event in events[:-1] for keys in event.get("presses", [event.get("keys")])]
    assert [int(keys[-1], 16) for keys in presses] == typed
    assert events[-1] == {"kind": "release"}
    viewer.sock.close()


def test_giving_control_back_does_not_wait_for_a_viewer_whose_input_ended(api, monkeypatch):
    monkeypatch.setattr("alysis_code.owl_computer.host.TYPING_DRAIN_SECONDS", 8)
    guest, computers, server = api
    computers.start("owl")
    post(server, "/v1/owls/owl/control", {"held": True})
    typed, taken = [], threading.Event()

    def slowly(event):
        taken.set()
        time.sleep(0.5)
        typed.append(event)

    def refused(event):
        raise RuntimeError("not taken")

    slow, ended = InputQueue(slowly), threading.Event()
    lost = InputQueue(refused, lost=ended.set)
    with computers.typing("owl", slow), computers.typing("owl", lost):
        slow.put({"kind": "key", "keys": ["0x61"]})
        lost.put({"kind": "key", "keys": ["0x62"]})
        assert taken.wait(5) and ended.wait(5)
        # The bridge of the viewer whose key was refused ends, letting go of what is pressed.
        lost.close({"kind": "release"})
        started = time.monotonic()
        assert computers.give_back("owl")["control"] == "owl"
        assert time.monotonic() - started < 4
    assert typed == [{"kind": "key", "keys": ["0x61"]}]
    slow.close()


def test_moving_the_mouse_on_does_not_keep_the_owl_from_its_computer(api, monkeypatch):
    monkeypatch.setattr("alysis_code.owl_computer.host.TYPING_DRAIN_SECONDS", 8)
    guest, computers, server = api
    computers.start("owl")
    viewer = watching(server)
    post(server, "/v1/owls/owl/control", {"held": True})
    guest.input_seconds = 0.1
    viewer.send(key(True, 0x61) + key(True, 0xFF0D))
    assert wait_for(lambda: guest.inputs)
    moving, moved = threading.Event(), threading.Event()

    def move():
        at = 0
        while not moving.is_set():
            at = (at + 1) % 500
            viewer.send(pointer(0, at, 7))
            moved.set()
            time.sleep(0.01)

    mouse = threading.Thread(target=move)
    try:
        mouse.start()
        assert moved.wait(5)
        started = time.monotonic()
        assert computers.give_back("owl")["control"] == "owl"
        took = time.monotonic() - started
        # Whatever the person still does reaches nobody: the owl's computer is let go of last.
        time.sleep(0.4)
        assert guest.inputs[-1][1] == {"kind": "release"}
    finally:
        moving.set()
        mouse.join(5)
    assert took < 4
    # The same viewer's hands work again once the person takes the computer again.
    guest.input_seconds = 0
    post(server, "/v1/owls/owl/control", {"held": True})
    viewer.send(key(True, 0x63))
    assert wait_for(lambda: guest.inputs[-1][1] == {"kind": "key", "keys": ["0x63"]})
    viewer.sock.close()


def test_giving_control_back_waits_for_each_viewers_typing_and_ends_what_never_arrives(api):
    guest, computers, server = api
    computers.start("owl")
    post(server, "/v1/owls/owl/control", {"held": True})

    class Typing:
        def __init__(self, arrives):
            self.arrives, self.calls = arrives, []

        def takes(self, more):
            self.calls.append(("takes", more))

        def drain(self, seconds):
            # What reached the computer by now, when the owl's hands come back.
            self.calls.append(("drain", seconds, len(guest.inputs)))
            return self.arrives

        def abandon(self):
            self.calls.append(("abandon",))

    arriving, stuck = Typing(True), Typing(False)
    with computers.typing("owl", arriving), computers.typing("owl", stuck):
        status, body = post(server, "/v1/owls/owl/control", {"held": False})
    assert status == 200 and body["control"] == "owl"
    # Both viewers were waited for before anything was let go, and the one whose keys never
    # arrived was ended (it shows disconnected) rather than typing on under the owl's hands.
    # Neither took anything more until the owl had its computer again.
    drained = ("drain", TYPING_DRAIN_SECONDS, 0)
    assert arriving.calls == [("takes", False), drained, ("takes", True)]
    assert stuck.calls == [("takes", False), drained, ("abandon",), ("takes", True)]
    assert [event for _, event in guest.inputs] == [{"kind": "release"}]
    # A viewer that has ended is not waited for.
    post(server, "/v1/owls/owl/control", {"held": True})
    post(server, "/v1/owls/owl/control", {"held": False})
    assert arriving.calls.count(drained) == 1 and stuck.calls.count(drained) == 1


def test_while_the_person_drives_the_owl_may_be_let_look_at_the_screen_but_never_act(api):
    guest, computers, server = api
    computers.start("owl")
    status, body = post(server, "/v1/owls/owl/looks", {"allowed": True})
    assert status == 200 and body["looks"] is False  # nobody drives it: nothing to let
    computers.call("owl", "computer_observe", {})

    status, body = post(server, "/v1/owls/owl/control", {"held": True})
    assert status == 200 and body["control"] == "person" and body["looks"] is False
    with pytest.raises(ControlHeld, match="Wait until they give it back"):
        computers.call("owl", "computer_observe", {})

    status, body = post(server, "/v1/owls/owl/looks", {"allowed": True})
    assert status == 200 and body["looks"] is True and body["control"] == "person"
    computers.call("owl", "computer_observe", {})  # the screen, while the person drives
    # Its hands stay off, and nothing but the whole screen is seen: not the clipboard, and not
    # the browser's own looks, which would start a closed browser under the person's hands.
    for name, arguments in (
        ("computer_click", {"source_id": "screen", "x": 10, "y": 10}),
        ("computer_read_clipboard", {}),
        ("browser_screenshot", {}),
    ):
        with pytest.raises(ControlHeld, match="computer_observe shows the screen"):
            computers.call("owl", name, arguments)
    assert guest.inputs == []

    status, body = post(server, "/v1/owls/owl/looks", {"allowed": False})
    assert status == 200 and body["looks"] is False
    with pytest.raises(ControlHeld, match="Wait until they give it back"):
        computers.call("owl", "computer_observe", {})

    # Giving it back ends the looking: the next hold starts with the owl's eyes shut too.
    post(server, "/v1/owls/owl/looks", {"allowed": True})
    status, body = post(server, "/v1/owls/owl/control", {"held": False})
    assert status == 200 and body["looks"] is False
    status, body = post(server, "/v1/owls/owl/control", {"held": True})
    assert body["looks"] is False
    with pytest.raises(ControlHeld):
        computers.call("owl", "computer_observe", {})
    assert post(server, "/v1/owls/owl/looks", {"allowed": "yes"})[0] == 400


def test_a_viewer_needs_its_credential_and_it_ends_with_the_computer(api):
    _, computers, server = api
    assert Viewer(server.url, "/v1/viewer/" + "x" * 43).status == 404
    computers.start("owl")
    secret = computers.viewer("owl")
    computers.stop("owl")
    with pytest.raises(NotInControl):
        computers.viewer_stream(secret)
    computers.start("owl")
    with pytest.raises(NotInControl):
        computers.viewer_stream(secret)
    with pytest.raises(NotInControl):
        computers.human_input("owl", {"kind": "release"})
