"""Private, read-only RFB streams. No listening socket or input authority.

x11vnc runs over an inherited socketpair on the executor's own display. Human
input still requires ComputerControls; RFB cannot inject keys or clipboard data.
Streams are bounded, ordered, never replayed, and expire when a viewer leaves.
This module also runs standalone in the offline desktop namespace.
"""

from __future__ import annotations

import base64
import re
import select
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field

MAX_INPUT = 32768
MAX_OUTPUT = 192 * 1024
# A viewer that is still there asks again within this long, once the computer is free to answer.
VIEWER_SECONDS = 15
# How long one request can hold the only connection into a Mac owl's computer, with the viewer's next
# one waiting behind it (local_vm.LONGEST_REQUEST_SECONDS; a test keeps the two the same, since this
# file runs alone in the computer).
LINE_SECONDS = 65


def validate(value):
    if not isinstance(value, dict) or set(value) != {"client_id", "action", "sequence", "data"}:
        raise ValueError("Invalid desktop stream request.")
    if not isinstance(value["client_id"], str) or not re.fullmatch(
        r"[a-f0-9]{32}", value["client_id"]
    ):
        raise ValueError("Invalid desktop stream identity.")
    if value["action"] not in {"open", "exchange", "read", "write", "close"}:
        raise ValueError("Invalid desktop stream action.")
    if type(value["sequence"]) is not int or not 0 <= value["sequence"] <= 2**53 - 1:
        raise ValueError("Invalid desktop stream sequence.")
    data = value["data"]
    if not isinstance(data, str) or len(data) > 43692:
        raise ValueError("Desktop stream request too large.")
    raw = base64.b64decode(data, validate=True)
    if len(raw) > MAX_INPUT or (value["action"] not in {"exchange", "write"} and raw):
        raise ValueError("Invalid desktop stream data.")
    return raw


@dataclass
class _Stream:
    connection: socket.socket
    process: subprocess.Popen
    touched: float = field(default_factory=time.monotonic)
    mode: str | None = None
    sequences: dict = field(default_factory=dict)
    busy: set = field(default_factory=set)


class RfbSessions:
    def __init__(self, display, env):
        if not re.fullmatch(r":[0-9]{1,5}", display):
            raise ValueError("A private display is required.")
        self.display, self.env = display, env
        self.sessions = {}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        threading.Thread(target=self._reap, daemon=True).start()

    def _drop(self, identity):
        item = self.sessions.pop(identity, None)
        if item:
            process = item.process
            try:
                item.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            item.connection.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1)

    def _reap(self):
        while not self.stopped.wait(2):
            with self.lock:
                for identity, item in list(self.sessions.items()):
                    quiet = time.monotonic() - item.touched
                    if quiet > LINE_SECONDS + VIEWER_SECONDS or item.process.poll() is not None:
                        self._drop(identity)

    def _make_room(self):
        """A stream kept only in case its viewer waits behind a long request gives its place to a
        new viewer: requests keep their order, so that viewer would have asked before this one."""
        if len(self.sessions) >= 2:
            identity, item = min(self.sessions.items(), key=lambda entry: entry[1].touched)
            if time.monotonic() - item.touched > VIEWER_SECONDS:
                self._drop(identity)

    def close(self):
        self.stopped.set()
        with self.lock:
            for identity in list(self.sessions):
                self._drop(identity)

    def exchange(self, value):
        data = validate(value)
        identity, action, sequence = (value[k] for k in ("client_id", "action", "sequence"))
        with self.lock:
            if self.stopped.is_set():
                raise ValueError("Desktop stream closed.")
            if action == "close":
                self._drop(identity)
                return {"data": "", "sequence": sequence, "closed": True}
            if action == "open":
                self._make_room()
                if sequence != 0 or identity in self.sessions or len(self.sessions) >= 2:
                    raise ValueError("Desktop stream already open or busy.")
                parent, child = socket.socketpair()
                try:
                    process = subprocess.Popen(
                        [
                            "/usr/bin/x11vnc",
                            "-norc",
                            "-inetd",
                            "-display",
                            self.display,
                            # The trusted worker and shared X server have separate
                            # IPC namespaces. MIT-SHM cannot cross that boundary.
                            "-noshm",
                            "-viewonly",
                            "-nosel",
                            "-noclipboard",
                            "-no6",
                            "-nolookup",
                            "-quiet",
                            "-nopw",
                            "-wait",
                            "20",
                        ],
                        stdin=child,
                        stdout=child,
                        stderr=subprocess.DEVNULL,
                        env=self.env,
                        close_fds=True,
                    )
                except BaseException:
                    parent.close()
                    raise
                finally:
                    child.close()
                parent.settimeout(1)
                self.sessions[identity] = _Stream(parent, process)
            item = self.sessions.get(identity)
            if not item:
                raise ValueError("Desktop stream expired; reconnect explicitly.")
            try:
                if action != "open":
                    mode = "exchange" if action == "exchange" else "duplex"
                    if (
                        item.mode not in {None, mode}
                        or sequence != item.sequences.get(action, 0) + 1
                    ):
                        raise ValueError("Desktop stream sequence mismatch.")
                    item.mode = mode
                if action in item.busy or "open" in item.busy:
                    raise ValueError("Concurrent desktop stream request.")
                item.sequences[action] = sequence
                item.busy.add(action)
                item.touched = time.monotonic()
                connection = item.connection.dup()
            except BaseException:
                self._drop(identity)
                raise
        try:
            with connection:
                if data:
                    connection.sendall(data)
                output = bytearray()
                # A duplex write or close can wake this socket at any time.
                wait = 0.75 if action == "read" else 0.1
                if action != "write" and select.select([connection], [], [], wait)[0]:
                    while len(output) < MAX_OUTPUT:
                        chunk = connection.recv(min(65536, MAX_OUTPUT - len(output)))
                        if not chunk:
                            raise ValueError("Desktop stream disconnected.")
                        output.extend(chunk)
                        if not select.select([connection], [], [], 0)[0]:
                            break
            with self.lock:
                if self.sessions.get(identity) is not item or item.process.poll() is not None:
                    raise ValueError("Desktop stream unavailable.")
                item.busy.remove(action)
            reply = {"sequence": sequence, "data": base64.b64encode(output).decode()}
            if action == "open":
                reply["duplex"] = True
            return reply
        except BaseException:
            with self.lock:
                if self.sessions.get(identity) is item:
                    self._drop(identity)
            raise
