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
from contextlib import AbstractContextManager, nullcontext

WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME = 64 * 1024
# The computer's stream takes at most this much in one write (desktop_rfb.MAX_INPUT).
MAX_WRITE = 32 * 1024
POINTER_INTERVAL = 0.05

CAPS_LOCK = 0xFFE5
CONTROLS = frozenset({0xFFE3, 0xFFE4})
PASTE_KEYS = frozenset({0x56, 0x76})  # V and v
# One paste event of the computer's input holds this much text (human_input.validate); a longer
# text goes in several, up to this much.
PASTE_CHARS = 8000
MAX_PASTE_CHARS = 200_000
# Key presses the computer's input takes in one event (human_input.MAX_PRESSES).
RUN_OF_PRESSES = 32
# X11 modifier keysyms: held with the next key, never pressed alone.
MODIFIERS = frozenset(
    {
        0xFFE1,  # Shift_L
        0xFFE2,  # Shift_R
        0xFFE3,  # Control_L
        0xFFE4,  # Control_R
        CAPS_LOCK,
        0xFFE7,  # Meta_L
        0xFFE8,  # Meta_R
        0xFFE9,  # Alt_L
        0xFFEA,  # Alt_R
        0xFFEB,  # Super_L
        0xFFEC,  # Super_R
        0xFE03,  # ISO_Level3_Shift (AltGr)
    }
)
SHIFT_L = 0xFFE1
SHIFTS = frozenset({0xFFE1, 0xFFE2})
ALTGR = 0xFE03
# Held with a key to press a combination, as opposed to typing a character: Control, Meta, Alt
# and Super.
COMBINING = frozenset({0xFFE3, 0xFFE4, 0xFFE7, 0xFFE8, 0xFFE9, 0xFFEA, 0xFFEB, 0xFFEC})
# The letters X11 itself pairs as capital and small (Xlib's XConvertCase), by their own keysym
# numbers: Latin-1 to Latin-4, Cyrillic, Greek and Latin-9. An X server pairs them the same way:
# a key that carries one of these alone types the small letter, and the capital with Shift.
CAPITALS = (
    (0x41, 0x5A), (0xC0, 0xD6), (0xD8, 0xDE),
    (0x1A1, 0x1A1), (0x1A3, 0x1A6), (0x1A9, 0x1AC), (0x1AE, 0x1AF), (0x1C0, 0x1DE),
    (0x2A1, 0x2A6), (0x2AB, 0x2AC), (0x2C5, 0x2DE),
    (0x3A3, 0x3AC), (0x3BD, 0x3BD), (0x3C0, 0x3DE),
    (0x6B1, 0x6BF), (0x6E0, 0x6FF),
    (0x7A1, 0x7AB), (0x7C1, 0x7D9),
    (0x13BC, 0x13BC), (0x13BE, 0x13BE),
)  # fmt: skip
SMALLS = (
    (0x61, 0x7A), (0xB5, 0xB5), (0xDF, 0xF6), (0xF8, 0xFF),
    (0x1B1, 0x1B1), (0x1B3, 0x1B6), (0x1B9, 0x1BC), (0x1BE, 0x1BF), (0x1E0, 0x1FE),
    (0x2B1, 0x2B6), (0x2BB, 0x2BC), (0x2E5, 0x2FE),
    (0x3B3, 0x3BC), (0x3BF, 0x3BF), (0x3E0, 0x3FE),
    (0x6A1, 0x6AF), (0x6C0, 0x6DF),
    (0x7B1, 0x7B5), (0x7B7, 0x7B9), (0x7BB, 0x7BB), (0x7E1, 0x7F9),
    (0x13BD, 0x13BD),
)  # fmt: skip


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


def prints(keysym: int) -> bool:
    """Whether a keysym is a character that shows (not a space, a function key or a modifier):
    the keysym sets below the function keys, and the Unicode keysyms."""
    return 0x21 <= keysym <= 0x7E or 0xA1 <= keysym < 0xFD00 or 0x01000100 <= keysym <= 0x0110FFFF


def letter_case(keysym: int) -> str | None:
    """Whether a letter that has both forms is the "capital" or the "small" one; None for any
    other key."""
    if keysym >= 0x01000100:
        letter = chr(keysym - 0x01000000)
        if letter.lower() != letter:
            return "capital"
        return "small" if letter.upper() != letter else None
    if any(first <= keysym <= last for first, last in CAPITALS):
        return "capital"
    return "small" if any(first <= keysym <= last for first, last in SMALLS) else None


def held_with(keysym: int, held: list[int]) -> list[int]:
    """The modifiers to hold in the computer with a key the viewer sent while ``held`` were down.

    For a character, the viewer sends what the person's own keyboard layout made of the key with
    the Shift or AltGr they hold. Held again in the computer, those would choose another character
    of its layout (a German Shift+7 is "/", and Shift with "/" on the computer's layout is "?").
    So AltGr never goes with a character, and Shift goes with it only where the character needs
    it: for a capital letter, which a key that carries it alone types only with Shift. The
    computer's input presses whatever else its own layout needs for the character. A letter in
    a combination (with Control, Alt, Meta or Super) keeps Shift as the person holds it, and so
    does every key that is not a character that shows (Tab, the arrows, the space bar).
    """
    if not prints(keysym):
        return held
    case = letter_case(keysym)
    shift = next((key for key in held if key in SHIFTS), None)
    if case is not None and any(key in COMBINING for key in held):
        wanted = shift
    else:
        wanted = (shift or SHIFT_L) if case == "capital" else None
    kept = [key for key in held if key not in SHIFTS and key != ALTGR]
    return kept if wanted is None else [*kept, wanted]


class RfbClient:
    """Reads what a viewer sends: its handshake and picture requests go to the computer's
    stream unchanged, its key and pointer messages become input events, and the clipboard text
    it sends goes with the Ctrl+V that follows it. Anything else is
    dropped. A message this cannot read ends the viewer, since the stream cannot be resynced."""

    def __init__(self):
        self._buffer = bytearray()
        self._phase = "version"
        self._minor = 8
        self.modifiers: list[int] = []
        # The person's clipboard text, sent just before the Ctrl+V that is to paste it.
        self._copied: str | None = None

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
            # A length below zero marks the extended form, which this computer does not announce.
            return None if len(buffer) < 8 else 8 + abs(struct.unpack("!i", buffer[4:8])[0])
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
        elif kind == 6:
            # Held here until it is pasted: a clipboard only reaches the computer with a paste.
            # Latin-1, as RFB's own message has it; a viewer sends other text as keys.
            plain = message[4] < 0x80
            self._copied = message[8:].decode("latin-1").replace("\0", "") if plain else None
        # 251 (desktop size): the person's screen size stays theirs.

    def _key(self, down: bool, keysym: int, events: list[dict]) -> None:
        if keysym in MODIFIERS:
            if down and keysym not in self.modifiers:
                self.modifiers.append(keysym)
            elif not down and keysym in self.modifiers:
                self.modifiers.remove(keysym)
            return
        if not down or not 0 < keysym <= 0x1FFFFFFF:
            return
        copied, self._copied = self._copied, None
        if copied and keysym in PASTE_KEYS and set(self.modifiers) <= CONTROLS and self.modifiers:
            if len(copied) <= MAX_PASTE_CHARS:
                events.extend(
                    {
                        "kind": "text",
                        "text": copied[start : start + PASTE_CHARS],
                        **({"rest": True} if start else {}),
                    }
                    for start in range(0, len(copied), PASTE_CHARS)
                )
            return
        held = [keysym_name(key) for key in held_with(keysym, self.modifiers)][-3:]
        events.append({"kind": "key", "keys": [*held, keysym_name(keysym)]})

    def _pointer(self, mask: int, x: int, y: int, events: list[dict]) -> None:
        x, y = min(x, 2559), min(y, 1599)
        # Ctrl or Shift held with a click or the wheel: a selection extended, a link in a new tab.
        names = [keysym_name(key) for key in self.modifiers if key != CAPS_LOCK][-3:]
        held = {"keys": names} if names else {}
        for bit, ticks in ((8, -1), (16, 1), (32, 0), (64, 0)):
            # Wheel up and down; sideways wheels are not passed.
            if mask & bit and ticks:
                events.append({"kind": "scroll", "x": x, "y": y, "ticks": ticks, **held})
        # RFB counts left, middle, right; the computer's input counts left, right, middle.
        buttons = (mask & 1) | (2 if mask & 4 else 0) | (4 if mask & 2 else 0)
        events.append(
            {"kind": "pointer", "x": x, "y": y, "buttons": buttons, **(held if buttons else {})}
        )


class InputQueue:
    """The person's input, in order, on one thread, and all of it. A pointer move waiting behind
    another move replaces it, and moves go at most every ``POINTER_INTERVAL``; a press or a release
    keeps the place it was made at. Key presses that wait together go as one event (a text sent as
    keys, or typing faster than the computer answers), in their order. When ``LIMIT`` events wait,
    ``put`` waits for room, so a viewer that sends faster than the computer takes it is read no
    faster than that. ``send`` answers False for a pasted text that nothing took: the rest of that
    same text (``rest``) is then left out, so it never lands with a part missing."""

    LIMIT = 512

    def __init__(
        self,
        send: Callable[[dict], bool | None],
        *,
        clock=time.monotonic,
        lost: Callable[[], None] | None = None,
    ):
        self._send = send
        self._clock = clock
        self._lost = lost
        self._items: deque = deque()
        self._ready = threading.Condition()
        self._closed = False
        self._takes = True
        self._sending = False
        self._paste_ignored = False
        self._buttons = 0
        self._last_move = float("-inf")
        # The buttons of the newest pointer event put here, and whether that event only moved.
        self._put_buttons = 0
        self._put_moved = False
        self._thread = threading.Thread(target=self._run, name="owl-computer-input", daemon=True)
        self._thread.start()

    def put(self, event: dict) -> None:
        with self._ready:
            moved = event["kind"] == "pointer" and event["buttons"] == self._put_buttons
            while self._takes and not self._closed and not self._joined(event, moved):
                if len(self._items) < self.LIMIT:
                    self._items.append(event)
                    break
                self._ready.wait()
            if event["kind"] == "pointer":
                self._put_buttons, self._put_moved = event["buttons"], moved
            self._ready.notify_all()

    def _joined(self, event: dict, moved: bool) -> bool:
        """Whether ``event`` went into the last one that waits."""
        last = self._items[-1] if self._items else None
        if last is None:
            return False
        if moved and last["kind"] == "pointer" and self._put_moved:
            self._items[-1] = event
            return True
        if (
            event["kind"] == "key"
            and last["kind"] in {"key", "presses"}
            and len(last.get("presses", ())) < RUN_OF_PRESSES
        ):
            before = last["presses"] if last["kind"] == "presses" else [last["keys"]]
            self._items[-1] = {"kind": "presses", "presses": [*before, event["keys"]]}
            return True
        return False

    def takes(self, more: bool) -> None:
        """Whether this input takes what the viewer sends from now on. What waits still goes."""
        with self._ready:
            self._takes = more
            self._ready.notify_all()

    def close(self, last: dict | None = None) -> None:
        """Send what waits, then ``last``, and stop. An input that has already ended sends
        nothing more, so ``last`` does not wait in it either."""
        with self._ready:
            if last is not None and not self._closed:
                self._items.append(last)
            self._closed = True
            self._ready.notify_all()
        self._thread.join(timeout=5)

    def drain(self, seconds: float) -> bool:
        """Wait until everything put so far has gone to the computer, or this input ended.
        False if some of it still waits after ``seconds``."""
        deadline = time.monotonic() + seconds
        with self._ready:
            while self._items or self._sending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._ready.wait(remaining)
        return True

    def abandon(self) -> None:
        """End this input without sending what still waits, and tell the viewer (``lost``)."""
        with self._ready:
            ended = self._closed and not self._items
            self._items.clear()
            self._closed = True
            self._ready.notify_all()
        if not ended and self._lost is not None:
            self._lost()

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
                if not event.pop("rest", False):
                    self._paste_ignored = False
                elif self._paste_ignored:
                    self._ready.notify_all()
                    continue
                self._sending = True
                self._ready.notify_all()
            try:
                self._paste_ignored = self._send(event) is False
            except Exception:
                # The computer did not take it, or it stopped: nothing more of this viewer is
                # sent, and the viewer is told (``lost``), so the person never types on unseen.
                with self._ready:
                    self._items.clear()
                    self._closed = True
                    self._sending = False
                    self._ready.notify_all()
                if self._lost is not None:
                    self._lost()
                return
            with self._ready:
                self._sending = False
                self._ready.notify_all()
            if event["kind"] == "pointer":
                self._buttons = event["buttons"]
                self._last_move = self._clock()


def bridge(
    ws: WebSocket,
    exchange: Callable[[dict], dict],
    deliver: Callable[[dict], bool | None],
    typing: Callable[[InputQueue], AbstractContextManager] | None = None,
) -> None:
    """Carry one viewer until either side ends: the computer's picture to the viewer, the
    viewer's picture requests to the computer's stream, its input to ``deliver``. ``typing``
    holds the viewer's input while it lasts, so giving control back can wait for it.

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

    def input_lost() -> None:
        # The viewer shows it is disconnected; reconnecting shows the screen as it is now.
        stop.set()
        ws.close(1011)

    inputs = InputQueue(deliver, lost=input_lost)
    held = typing(inputs) if typing is not None else nullcontext()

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
        with held:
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
    finally:
        reader.join(timeout=2)
        try:
            exchange({"client_id": client_id, "action": "close", "sequence": 0, "data": ""})
        except Exception:
            pass
        ws.close(1000)
