"""A command's output, kept in a fixed amount of memory.

``Popen.communicate`` keeps everything a command prints. A command that never stops printing,
for example a tool that repeats its question because nobody can answer it, fills the memory of
the computer within seconds, and the system then ends Alysis or another program. Here the first
and the last part of each stream are kept and the command goes on until it ends or its time is
up.
"""

from __future__ import annotations

import io
import os
import selectors
import subprocess
import threading
import time
from typing import Any

# Per stream, half from its start and half from its end. Far above what is shown to a model, so
# that programs whose whole output is read (a listing as JSON) are not cut short.
KEPT_BYTES = 32 * 1024 * 1024
_CHUNK = 64 * 1024
_POPEN = subprocess.Popen


class KeptStream:
    """The start and the end of a stream, and how much was left out between them."""

    def __init__(self, most: int) -> None:
        self._half = most // 2
        self._start = bytearray()
        self._end = bytearray()
        self._left_out = 0
        # One thread may still read while another asks for the output so far.
        self._lock = threading.Lock()

    def add(self, data: bytes) -> None:
        with self._lock:
            room = self._half - len(self._start)
            if room > 0:
                self._start += data[:room]
                data = data[room:]
            self._end += data
            # Only now and then, so that each byte is moved once on average.
            if len(self._end) > 2 * self._half:
                self._drop(len(self._end) - self._half)

    def _drop(self, count: int) -> None:
        del self._end[:count]
        self._left_out += count

    def value(self) -> bytes:
        with self._lock:
            return self._value()

    def _value(self) -> bytes:
        if len(self._end) > self._half:
            self._drop(len(self._end) - self._half)
        if not self._left_out:
            return bytes(self._start + self._end)
        start = self._start[: len(self._start) - _begun_character(self._start)]
        end = self._end[_rest_of_character(self._end) :]
        left_out = self._left_out + len(self._start) - len(start) + len(self._end) - len(end)
        return bytes(start + f"\n...({left_out} bytes omitted)...\n".encode() + end)


def _begun_character(data: bytearray) -> int:
    """How many bytes at the end are a UTF-8 character whose other bytes are missing."""
    for count, byte in enumerate(reversed(data[-3:]), 1):
        if byte & 0xC0 != 0x80:
            length = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
            return count if length > count else 0
    return 0


def _rest_of_character(data: bytearray) -> int:
    """How many bytes at the start belong to a UTF-8 character that began before them."""
    count = 0
    while count < min(3, len(data)) and data[count] & 0xC0 == 0x80:
        count += 1
    return count


def keep_output_bounded(process: Any, most: int | None = None) -> None:
    """Let ``process.communicate`` keep at most ``most`` bytes of each output stream.

    Everything else about it stays: it can be called again after its timeout, raises
    ``TimeoutExpired`` with the output so far, and returns text for a process in text mode.
    A process that isn't a real one, or whose caller reads it in a way of its own, is left alone.
    """
    if not isinstance(process, _POPEN) or process.stdout is None or process.stderr is None:
        return
    if "communicate" in vars(process):
        return
    process.communicate = _Reader(process, KEPT_BYTES if most is None else most).communicate


class _Reader:
    def __init__(self, process: subprocess.Popen[Any], most: int) -> None:
        self._process = process
        self._streams = (process.stdout, process.stderr)
        self._kept = (KeptStream(most), KeptStream(most))
        self._open: list[int] = []
        self._threads: list[threading.Thread] | None = None
        self._started = False
        self._result: tuple[Any, Any] | None = None

    def communicate(self, input: Any = None, timeout: float | None = None) -> tuple[Any, Any]:
        if self._result is not None:
            return self._result
        deadline = None if timeout is None else time.monotonic() + timeout
        if self._started and input:
            raise ValueError("Cannot send input after starting communication")
        if not self._started:
            self._started = True
            self._open = [0, 1]
            # select() can't wait for a pipe on Windows, and writing the input may take as long
            # as the command needs to read it, so both have threads read meanwhile.
            if os.name == "nt" or input is not None:
                self._start_threads()
            self._send(input)
        if self._threads is not None:
            for thread in self._threads:
                thread.join(self._remaining(deadline))
                if thread.is_alive():
                    self._expire(timeout)
        else:
            self._read_until(deadline, timeout)
        try:
            self._process.wait(timeout=self._remaining(deadline))
        except subprocess.TimeoutExpired:
            self._expire(timeout)
        stdout, stderr = (
            self._as_text(kept.value(), stream)
            for kept, stream in zip(self._kept, self._streams, strict=True)
        )
        self._result = stdout, stderr
        return self._result

    @staticmethod
    def _remaining(deadline: float | None) -> float | None:
        return None if deadline is None else max(0.0, deadline - time.monotonic())

    def _expire(self, timeout: float | None) -> None:
        raise subprocess.TimeoutExpired(
            self._process.args,
            timeout or 0,
            output=self._kept[0].value() or None,
            stderr=self._kept[1].value() or None,
        )

    def _send(self, input: Any) -> None:
        stdin = self._process.stdin
        if stdin is None:
            return
        try:
            if input:
                stdin.write(input)
        except OSError:
            pass  # The command ended, or closed its input, without reading all of it.
        try:
            stdin.close()
        except OSError:
            pass

    def _start_threads(self) -> None:
        def read(stream: Any, kept: KeptStream) -> None:
            raw = getattr(stream, "buffer", stream)
            try:
                while data := raw.read1(_CHUNK):
                    kept.add(data)
            finally:
                stream.close()

        self._threads = [
            threading.Thread(target=read, args=pair, daemon=True)
            for pair in zip(self._streams, self._kept, strict=True)
        ]
        for thread in self._threads:
            thread.start()

    def _read_until(self, deadline: float | None, timeout: float | None) -> None:
        with selectors.DefaultSelector() as selector:
            for number in self._open:
                selector.register(self._streams[number], selectors.EVENT_READ, number)
            while self._open:
                remaining = self._remaining(deadline)
                ready = selector.select(remaining)
                for key, _events in ready:
                    data = os.read(key.fd, _CHUNK)
                    if data:
                        self._kept[key.data].add(data)
                        continue
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                    self._open.remove(key.data)
                # Read at least once, and stop even when the output never pauses.
                if self._open and remaining is not None and self._remaining(deadline) == 0:
                    self._expire(timeout)

    def _as_text(self, data: bytes, stream: Any) -> Any:
        if not isinstance(stream, io.TextIOWrapper):
            return data
        text = data.decode(stream.encoding, stream.errors or "strict")
        return text.replace("\r\n", "\n").replace("\r", "\n")


def start_and_end(text: str, *, max_chars: int) -> tuple[str, bool]:
    """The start and the end of what a command printed, and whether anything is left out.

    What went wrong stands at the end, for example under a traceback. A model shown only the
    start read the stored output with one more request before it could correct anything.
    """
    if len(text) <= max_chars:
        return (text, False)
    start = text[: max_chars // 3]
    end = text[len(text) - (max_chars - len(start)) :]
    # Whole lines, unless a single line is longer than the part.
    start = start[: start.rfind("\n") + 1] or start
    end = end[end.find("\n") + 1 :] or end
    left_out = len(text) - len(start) - len(end)
    separator = "" if start.endswith("\n") else "\n"
    return (f"{start}{separator}...({left_out} characters left out)...\n{end}", True)
