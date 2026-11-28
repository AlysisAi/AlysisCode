"""Bounded computer messages over Azure's authenticated exec/stream socket.

The provider starts bounded, unprivileged stdio relays. No sandbox ingress,
controller credential in the guest, terminal echo, or automatic input replay.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from uuid import UUID, uuid4

from .compute import ComputeUncertain

MAX_REPLY = 4 * 1024 * 1024


class AzureComputerStream:
    """Keep frame capture off the ordered, non-replayable input channel."""

    def __init__(self, screen, inputs, *, open_channel=None):
        self._screen, self._inputs = screen, inputs
        self._open_channel = open_channel
        self._readers = {}
        self._closed = False
        self._closing = threading.Lock()

    @property
    def closed(self):
        return self._closed or self._screen.closed or self._inputs.closed

    def request(self, request, *, timeout):
        if self.closed:
            raise ComputeUncertain("Azure computer stream is disconnected.")
        operation = request.get("operation")
        if operation == "rfb" and self._open_channel:
            args = request["arguments"]
            client = args["client_id"]
            if args["action"] == "read":
                with self._closing:
                    if self._closed:
                        raise ComputeUncertain("Azure computer stream is disconnected.")
                    reader = self._readers.get(client)
                    if reader is None:
                        if len(self._readers) >= 2:
                            raise ComputeUncertain("Computer display is busy.")
                        reader = self._readers[client] = self._open_channel()
                # A lost read ends this viewer. Independent input remains usable.
                try:
                    reply = reader.read_frame(request, timeout=timeout)
                    if "error" in reply:
                        raise ComputeUncertain("Computer display is unavailable.")
                    return reply
                except Exception:
                    with self._closing:
                        if self._readers.get(client) is reader:
                            self._readers.pop(client)
                    reader.close()
                    raise
            if args["action"] == "close":
                with self._closing:
                    reader = self._readers.pop(client, None)
                if reader is not None:
                    reader.close()
        channel = self._screen if operation in {"screen", "rfb"} else self._inputs
        try:
            return channel.request(request, timeout=timeout)
        except Exception:
            self.close()
            raise

    def close(self):
        with self._closing:
            if self._closed:
                return
            self._closed = True
            readers, self._readers = self._readers, {}
        for reader in readers.values():
            reader.close()
        self._screen.close()
        self._inputs.close()


class AzureExecStream:
    def __init__(self, websocket, session, valid):
        self.websocket, self.session, self.valid = websocket, session, valid
        self.closed = False
        self._io = threading.Lock()
        self._closing = threading.Lock()
        self._buffer = b""
        self._ahead = None

    def start(self, argv):
        try:
            self.websocket.send(
                json.dumps(
                    {
                        "type": "start",
                        "start": {
                            "command": argv[0],
                            "args": argv[1:],
                            "environment": {"LANG": "C.UTF-8"},
                            "tty": True,
                            "stdin": True,
                            "height": 24,
                            "width": 80,
                        },
                    }
                )
            )
            ready = self._line(time.monotonic() + 10)
            if (
                ready
                != {
                    "ready": True,
                    "session": self.session,
                    "uid": 1000,
                    "protocol": "computer-stream-v2",
                }
                or not self.valid()
            ):
                raise ValueError
        except Exception:
            self.close()
            raise ComputeUncertain("Azure computer stream did not become ready.") from None

    def _line(self, deadline):
        while True:
            if b"\n" in self._buffer:
                line, self._buffer = self._buffer.split(b"\n", 1)
                if len(line) > MAX_REPLY:
                    raise ValueError
                return json.loads(line)
            if len(self._buffer) > MAX_REPLY or self.closed or time.monotonic() >= deadline:
                raise ValueError
            message = json.loads(
                self.websocket.recv(timeout=max(0.001, deadline - time.monotonic()))
            )
            kind = message.get("type", "").lower().replace("_", "")
            if kind == "stdout":
                data = message.get("data")
                if not isinstance(data, str) or len(data) > (MAX_REPLY + 1) * 4 // 3 + 4:
                    raise ValueError
                self._buffer += base64.b64decode(data, validate=True)
                if len(self._buffer) > MAX_REPLY + 1:
                    raise ValueError
            elif kind != "sessionid":
                # stderr/exit/error can contain private upstream details. End
                # the channel without copying them into application errors.
                raise ValueError

    def _send(self, wire):
        self.websocket.send(
            json.dumps({"type": "stdin", "data": base64.b64encode((wire + "\n").encode()).decode()})
        )

    def request(self, request, *, timeout):
        return self._request(request, timeout, read_ahead=False)

    def read_frame(self, request, *, timeout):
        from .desktop_rfb import validate

        if request["operation"] != "rfb" or request["arguments"]["action"] != "read":
            raise ValueError("Only display reads may be prefetched.")
        validate(request["arguments"])
        return self._request(request, timeout, read_ahead=True)

    def _request(self, request, timeout, *, read_ahead):
        wire = json.dumps(request, separators=(",", ":"))
        if (
            set(request) != {"id", "session", "operation", "arguments"}
            or request["session"] != self.session
            or UUID(request["id"]).hex != request["id"]
            or request["operation"] not in {"screen", "human_input", "rfb"}
            or not isinstance(request["arguments"], dict)
            or (request["operation"] == "screen" and request["arguments"])
            or len(wire.encode()) > 48000
            or not 0 < timeout <= 15
        ):
            raise ComputeUncertain("Invalid Azure computer stream request.")
        deadline = time.monotonic() + timeout
        if not self._io.acquire(timeout=timeout):
            raise ComputeUncertain("Azure computer stream is busy.")
        try:
            if self.closed or not self.valid() or time.monotonic() >= deadline:
                raise ValueError
            expected = request
            if self._ahead is None:
                self._send(wire)
            else:
                expected, self._ahead = self._ahead, None
                if not read_ahead or expected["arguments"] != request["arguments"]:
                    raise ValueError("Unexpected desktop read sequence.")
            if read_ahead and request["arguments"]["sequence"] < 2**53 - 1:
                # The guest can wait for the next change while this frame crosses Azure.
                # At most one bounded read is prefetched; it carries no viewer bytes.
                following = {
                    **request["arguments"],
                    "sequence": request["arguments"]["sequence"] + 1,
                }
                self._ahead = {**request, "id": uuid4().hex, "arguments": following}
                self._send(json.dumps(self._ahead, separators=(",", ":")))
            reply = self._line(deadline)
            if (
                not self.valid()
                or not isinstance(reply, dict)
                or reply.get("id") != expected["id"]
                or reply.get("session") != self.session
                or not (isinstance(reply.get("result"), dict) ^ isinstance(reply.get("error"), str))
            ):
                raise ValueError
            return {**reply, "id": request["id"]}
        except Exception:
            self.close()
            raise ComputeUncertain(
                "Azure computer stream receipt was not confirmed; do not replay."
            ) from None
        finally:
            self._io.release()

    def close(self):
        with self._closing:
            if self.closed:
                return
            self.closed = True
        try:
            self.websocket.close()
        except Exception:
            pass
        self._buffer = b""
