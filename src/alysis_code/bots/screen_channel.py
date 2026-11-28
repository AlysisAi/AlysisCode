"""Private read-only screen transport shared by the cloud bridge and offline child.

Standalone standard-library module: the offline jail mounts this file, never the
service source or credentials. Requests cannot select a display or invoke actions.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import threading
from types import MethodType
from uuid import UUID, uuid4


def receive(connection, *, limit=4 * 1024 * 1024):
    data = bytearray()
    while b"\n" not in data:
        part = connection.recv(65536)
        if not part or len(data) + len(part) > limit:
            raise ValueError("Incomplete or oversized screen message.")
        data.extend(part)
    line, rest = data.split(b"\n", 1)
    if rest:
        raise ValueError("Unexpected trailing screen data.")
    return json.loads(line)


def capture(directory, session, *, timeout=3):
    identity = uuid4().hex
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(str(directory / "screen.sock"))
        connection.sendall(json.dumps({"id": identity, "session": session}).encode() + b"\n")
        reply = receive(connection)
    if reply.get("id") != identity or reply.get("session") != session:
        raise ValueError("No current screen receipt.")
    pixels = base64.b64decode(reply["result"]["png"], validate=True)
    if len(pixels) > 2_000_000:
        raise ValueError("Screen exceeds allowance.")
    return pixels


def live(directory, session, args, *, timeout=4):
    identity = uuid4().hex
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(str(directory / "screen.sock"))
        connection.sendall(
            json.dumps(
                {"id": identity, "session": session, "operation": "rfb", "arguments": args}
            ).encode()
            + b"\n"
        )
        reply = receive(connection)
    if reply.get("id") != identity or reply.get("session") != session:
        raise ValueError("No current desktop stream receipt.")
    return reply["result"]


class ScreenServer:
    """Private read-only channel, independent of serialized agent operations.

    Only trusted worker code supplies a capture callback. Requests cannot select
    a display or execute an operation. Revocation fences in-flight captures.
    """

    def __init__(self, directory, session):
        self.session = session
        self.capture = None
        self.live = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(directory / "screen.sock"))
        os.chmod(directory / "screen.sock", 0o600)
        self.slots = threading.BoundedSemaphore(6)
        self.capture_lock = threading.Lock()
        self.listener.listen(6)
        self.listener.settimeout(0.2)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def bind(self, capture):
        with self.lock:
            current = self.capture
            if capture is current or (
                isinstance(capture, MethodType)
                and isinstance(current, MethodType)
                and capture.__self__ is current.__self__
                and capture.__func__ is current.__func__
            ):
                # Re-accessing an executor method creates a new bound-method
                # object. Input on that same display must not revoke its frame.
                return
            self.capture = capture

    def bind_live(self, live):
        with self.lock:
            current = self.live
            if live is current or (
                isinstance(live, MethodType)
                and isinstance(current, MethodType)
                and live.__self__ is current.__self__
                and live.__func__ is current.__func__
            ):
                return
            self.live = live

    def _serve(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            if not self.slots.acquire(blocking=False):
                connection.close()
                continue
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, connection):
        try:
            with connection:
                connection.settimeout(4)
                try:
                    request = receive(connection, limit=48000)
                    is_live = request.get("operation") == "rfb"
                    identity = request.get("id")
                    if (
                        set(request)
                        != (
                            {"id", "session", "operation", "arguments"}
                            if is_live
                            else {"id", "session"}
                        )
                        or request["session"] != self.session
                        or not isinstance(identity, str)
                        or UUID(identity).hex != identity
                    ):
                        raise ValueError("Invalid screen request.")
                    with self.lock:
                        capture = self.live if is_live else self.capture
                    if capture is None:
                        raise ValueError("No screen bound.")
                    if is_live:
                        result = capture(request["arguments"])
                    else:
                        with self.capture_lock:
                            result = capture()
                    with self.lock:
                        if (
                            capture is not (self.live if is_live else self.capture)
                            or self.stop.is_set()
                        ):
                            raise ValueError("Screen revoked.")
                    if not is_live and len(result) > 2_000_000:
                        raise ValueError("Screen exceeds allowance.")
                    reply = {
                        "id": identity,
                        "session": self.session,
                        "result": result if is_live else {"png": base64.b64encode(result).decode()},
                    }
                    connection.sendall(json.dumps(reply).encode() + b"\n")
                except Exception:
                    # Viewing never interrupts work or reports an old frame.
                    try:
                        connection.sendall(b'{"error":"Screen unavailable."}\n')
                    except OSError:
                        pass
        finally:
            self.slots.release()

    def close(self):
        self.bind(None)
        self.bind_live(None)
        self.stop.set()
        self.listener.close()
        self.thread.join(timeout=5)
