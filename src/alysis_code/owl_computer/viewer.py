"""Watching an owl's computer, and the person's hands on it while they hold control.

The person's viewer (noVNC in the Owls harness) speaks RFB over a WebSocket. Its picture comes
from the computer's own view-only stream (``bots/desktop_rfb.py``: x11vnc ``-viewonly``), so
nothing a viewer sends can reach the computer through RFB. The viewer's key and pointer messages
are read here instead: while the person holds control of the computer they become the computer's
checked human input (``bots/human_input.py``); otherwise they are dropped.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import socket
import struct
import threading
import time
from collections import deque
from collections.abc import Callable

WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 64 * 1024
# The computer's stream takes at most this much in one write (desktop_rfb.MAX_INPUT).
MAX_WRITE = 32 * 1024
POINTER_INTERVAL = 0.05

# X11 modifier keysyms: held with the next key, never pressed alone.
MODIFIERS = frozenset(
    {
        0xFFE1,  # Shift_L
        0xFFE2,  # Shift_R
        0xFFE3,  # Control_L
        0xFFE4,  # Control_R
        0xFFE5,  # Caps_Lock
        0xFFE7,  # Meta_L
        0xFFE8,  # Meta_R
        0xFFE9,  # Alt_L
        0xFFEA,  # Alt_R
        0xFFEB,  # Super_L
        0xFFEC,  # Super_R
        0xFE03,  # ISO_Level3_Shift (AltGr)
    }
)


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1(key.encode("ascii") + WS_GUID).digest()).decode()


class Closed(Exception):
    """The WebSocket closed."""


class WebSocket:
    """The server end of one RFC 6455 connection, binary messages only."""

    def __init__(self, reader, sock: socket.socket):
        self._reader = reader
        self._sock = sock
        self._send = threading.Lock()
        self.closed = False

    def _read(self, size: int) -> bytes:
        data = self._reader.read(size)
        if data is None or len(data) < size:
            raise Closed()
        return data

    def receive(self) -> bytes:
        """The next whole binary message."""
        message = bytearray()
        while True:
            head = self._read(2)
            final, opcode = head[0] & 0x80, head[0] & 0x0F
            if head[0] & 0x70 or not head[1] & 0x80:
                # Reserved bits, or a frame a browser did not mask.
                self.close(1002)
                raise Closed()
            length = head[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read(8))[0]
            if length > MAX_FRAME or len(message) + length > MAX_FRAME:
                self.close(1009)
                raise Closed()
            mask = self._read(4)
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(length)))
            if opcode == 0x8:
                self.close(1000)
                raise Closed()
            if opcode == 0x9:
                self._write(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode not in (0x0, 0x1, 0x2):
                self.close(1002)
                raise Closed()
            message.extend(payload)
            if final:
                return bytes(message)

    def send(self, data: bytes) -> None:
        self._write(0x2, data)

    def _write(self, opcode: int, data: bytes) -> None:
        length = len(data)
        if length < 126:
            head = struct.pack("!BB", 0x80 | opcode, length)
        elif length < 1 << 16:
            head = struct.pack("!BBH", 0x80 | opcode, 126, length)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 127, length)
        with self._send:
            if self.closed and opcode != 0x8:
                raise Closed()
            try:
                self._sock.sendall(head + data)
            except OSError:
                self.closed = True
                raise Closed() from None

    def close(self, code: int = 1000) -> None:
        if self.closed:
            return
        try:
            self._write(0x8, struct.pack("!H", code))
        except Closed:
            pass
        self.closed = True


def keysym_name(keysym: int) -> str:
    """A key as X11 reads it by name: every keysym has the hexadecimal form."""
    return f"0x{keysym:x}"


class RfbClient:
    """Reads what a viewer sends: its handshake and picture requests go to the computer's
    stream unchanged, its key and pointer messages become input events, anything else is
    dropped. A message this cannot read ends the viewer, since the stream cannot be resynced."""

    def __init__(self):
        self._buffer = bytearray()
        self._phase = "version"
        self._minor = 8
        self.modifiers: list[int] = []

    def feed(self, data: bytes) -> tuple[bytes, list[dict]]:
        """What to pass to the computer's stream, and the input events, from more bytes."""
        self._buffer.extend(data)
        passed = bytearray()
        events: list[dict] = []
        while True:
            size = self._next_size()
            if size is None or len(self._buffer) < size:
                return bytes(passed), events
            message = bytes(self._buffer[:size])
            del self._buffer[:size]
            self._take(message, passed, events)

    def _next_size(self) -> int | None:
        buffer = self._buffer
        if self._phase == "version":
            return 12
        if self._phase == "security":
            return 1
        if self._phase == "vnc_auth":
            return 16
        if self._phase == "init":
            return 1
        if not buffer:
            return None
        kind = buffer[0]
        if kind == 0:
            return 20
        if kind == 2:
            return None if len(buffer) < 4 else 4 + 4 * struct.unpack("!H", buffer[2:4])[0]
        if kind == 3:
            return 10
        if kind == 4:
            return 8
        if kind == 5:
            return 6
        if kind == 6:
            return None if len(buffer) < 8 else 8 + struct.unpack("!I", buffer[4:8])[0]
        if kind == 150:  # EnableContinuousUpdates
            return 10
        if kind == 248:  # Fence
            return None if len(buffer) < 9 else 9 + buffer[8]
        if kind == 251:  # SetDesktopSize
            return None if len(buffer) < 8 else 8 + 16 * buffer[6]
        raise ValueError("The viewer sent a message this computer does not read.")

    def _take(self, message: bytes, passed: bytearray, events: list[dict]) -> None:
        phase = self._phase
        if phase == "version":
            if not message.startswith(b"RFB 003.") or not message.endswith(b"\n"):
                raise ValueError("Not an RFB viewer.")
            self._minor = int(message[8:11])
            self._phase = "security" if self._minor >= 7 else "init"
            passed.extend(message)
            return
        if phase == "security":
            self._phase = "vnc_auth" if message[0] == 2 else "init"
            passed.extend(message)
            return
        if phase in {"vnc_auth", "init"}:
            self._phase = "init" if phase == "vnc_auth" else "messages"
            passed.extend(message)
            return
        kind = message[0]
        if kind in (0, 2, 3, 150, 248):
            passed.extend(message)
        elif kind == 4:
            down, keysym = message[1], struct.unpack("!I", message[4:8])[0]
            self._key(bool(down), keysym, events)
        elif kind == 5:
            mask, x, y = message[1], *struct.unpack("!HH", message[2:6])
            self._pointer(mask, x, y, events)
        # 6 (cut text) and 251 (desktop size): the person's clipboard and screen size stay theirs.

    def _key(self, down: bool, keysym: int, events: list[dict]) -> None:
        if keysym in MODIFIERS:
            if down and keysym not in self.modifiers:
                self.modifiers.append(keysym)
            elif not down and keysym in self.modifiers:
                self.modifiers.remove(keysym)
            return
        if not down or not 0 < keysym <= 0x1FFFFFFF:
            return
        held = [keysym_name(key) for key in self.modifiers][-3:]
        events.append({"kind": "key", "keys": [*held, keysym_name(keysym)]})

    def _pointer(self, mask: int, x: int, y: int, events: list[dict]) -> None:
        x, y = min(x, 2559), min(y, 1599)
        for bit, ticks in ((8, -1), (16, 1), (32, 0), (64, 0)):
            # Wheel up and down; sideways wheels are not passed.
            if mask & bit and ticks:
                events.append({"kind": "scroll", "x": x, "y": y, "ticks": ticks})
        # RFB counts left, middle, right; the computer's input counts left, right, middle.
        buttons = (mask & 1) | (2 if mask & 4 else 0) | (4 if mask & 2 else 0)
        events.append({"kind": "pointer", "x": x, "y": y, "buttons": buttons})


class InputQueue:
    """The person's input, in order, on one thread. A pointer move waiting behind another move
    with the same buttons replaces it, and such moves go at most every ``POINTER_INTERVAL``;
    presses, releases, keys and scrolls are never merged or dropped while there is room."""

    LIMIT = 512

    def __init__(self, send: Callable[[dict], None], *, clock=time.monotonic):
        self._send = send
        self._clock = clock
        self._items: deque = deque()
        self._ready = threading.Condition()
        self._closed = False
        self._buttons = 0
        self._last_move = float("-inf")
        self._thread = threading.Thread(target=self._run, name="owl-computer-input", daemon=True)
        self._thread.start()

    def put(self, event: dict) -> None:
        with self._ready:
            if self._closed or len(self._items) >= self.LIMIT:
                return
            last = self._items[-1] if self._items else None
            if (
                event["kind"] == "pointer"
                and last is not None
                and last["kind"] == "pointer"
                and last["buttons"] == event["buttons"]
            ):
                self._items[-1] = event
            else:
                self._items.append(event)
            self._ready.notify()

    def close(self, last: dict | None = None) -> None:
        """Send what waits, then ``last``, and stop."""
        with self._ready:
            if last is not None:
                self._items.append(last)
            self._closed = True
            self._ready.notify()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while True:
            with self._ready:
                while not self._items and not self._closed:
                    self._ready.wait()
                if not self._items:
                    return
                head = self._items[0]
                if head["kind"] == "pointer" and head["buttons"] == self._buttons:
                    wait = self._last_move + POINTER_INTERVAL - self._clock()
                    if wait > 0 and not self._closed:
                        self._ready.wait(wait)
                        continue
                event = self._items.popleft()
            try:
                self._send(event)
            except Exception:
                # Control ended or the computer stopped: nothing more of this viewer is sent.
                with self._ready:
                    self._items.clear()
                    self._closed = True
                return
            if event["kind"] == "pointer":
                self._buttons = event["buttons"]
                self._last_move = self._clock()


def bridge(
    ws: WebSocket,
    exchange: Callable[[dict], dict],
    deliver: Callable[[dict], None],
) -> None:
    """Carry one viewer until either side ends: the computer's picture to the viewer, the
    viewer's picture requests to the computer's stream, its input to ``deliver``.

    A computer whose stream reads and writes at once (``duplex``) is read on its own thread;
    an older image's stream answers each request with what it has, so one thread sends what the
    viewer wrote, possibly nothing, and passes on what comes back."""
    client_id = secrets.token_hex(16)
    sequences = {"read": 0, "write": 0, "exchange": 0}
    stop = threading.Event()
    outgoing = bytearray()
    outgoing_lock = threading.Lock()

    def call(action: str, data: bytes = b"") -> dict:
        if action in sequences:
            sequences[action] += 1
        return exchange(
            {
                "client_id": client_id,
                "action": action,
                "sequence": sequences.get(action, 0),
                "data": base64.b64encode(data).decode(),
            }
        )

    def show(reply: dict) -> bool:
        data = base64.b64decode(reply.get("data") or "")
        if data:
            ws.send(data)
        return bool(data)

    opened = call("open")
    show(opened)
    duplex = opened.get("duplex") is True
    inputs = InputQueue(deliver)

    def pictures():
        try:
            while not stop.is_set():
                if duplex:
                    shown = show(call("read"))
                else:
                    with outgoing_lock:
                        data = bytes(outgoing[:MAX_WRITE])
                        del outgoing[:MAX_WRITE]
                    shown = show(call("exchange", data)) or bool(data)
                if not shown:
                    # The stream waits for the screen itself; this only bounds one that does not.
                    stop.wait(0.02)
        except Exception:
            pass
        finally:
            stop.set()
            ws.close(1001)

    reader = threading.Thread(target=pictures, name="owl-computer-viewer", daemon=True)
    reader.start()
    client = RfbClient()
    try:
        while not stop.is_set():
            passed, events = client.feed(ws.receive())
            if duplex:
                for start in range(0, len(passed), MAX_WRITE):
                    call("write", passed[start : start + MAX_WRITE])
            elif passed:
                with outgoing_lock:
                    outgoing.extend(passed)
            for event in events:
                inputs.put(event)
    except (Closed, ValueError, OSError):
        pass
    finally:
        stop.set()
        inputs.close({"kind": "release"})
        reader.join(timeout=2)
        try:
            exchange({"client_id": client_id, "action": "close", "sequence": 0, "data": ""})
        except Exception:
            pass
        ws.close(1000)
