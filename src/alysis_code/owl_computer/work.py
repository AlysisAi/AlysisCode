"""Meter only work inside a running Cloud desktop. A view, a lease and a warm VM are not work."""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from contextlib import contextmanager

log = logging.getLogger(__name__)


class DesktopWork:
    def __init__(self, report, *, clock=time.time_ns):
        self._report = report
        self._clock = clock
        self._condition = threading.Condition()
        self._running: dict[str, str] = {}
        self._calls: dict[str, int] = {}
        self._since: dict[str, int] = {}
        self._pending = deque(maxlen=256)
        self._sender = None
        self._closed = False

    def observed(self, owl: str, allocation: str, running: bool) -> None:
        with self._condition:
            if running:
                if self._running.get(owl) != allocation:
                    self._since.pop(owl, None)
                self._running[owl] = allocation
                if owl in self._calls:
                    self._start(owl)
            elif self._running.get(owl) == allocation:
                self._running.pop(owl)
                # No end was observed while running. Leave the uncertain tail uncharged.
                self._since.pop(owl, None)

    @contextmanager
    def doing(self, owl: str, *, refused=()):
        with self._condition:
            self._calls[owl] = self._calls.get(owl, 0) + 1
            if owl in self._running:
                self._start(owl)
        dispatched = True
        try:
            yield
        except refused:
            dispatched = False
            raise
        finally:
            with self._condition:
                self._calls[owl] -= 1
                if not self._calls[owl]:
                    del self._calls[owl]
                    if dispatched:
                        self._flush(owl)
                    self._since.pop(owl, None)
                    self._condition.notify()

    def _start(self, owl):
        if self._closed or owl in self._since:
            return
        self._since[owl] = self._clock() // 1_000_000
        if self._sender is None:
            self._sender = threading.Thread(target=self._send, daemon=True, name="desktop-work")
            self._sender.start()
        self._condition.notify()

    def _flush(self, owl):
        if owl not in self._since:
            return
        start = self._since[owl]
        end = self._since[owl] = self._clock() // 1_000_000
        if 0 < end - start <= 15_000:
            self._pending.append((self._running[owl], start, end))

    def _send(self):
        while True:
            with self._condition:
                now = self._clock() // 1_000_000
                for owl, start in self._since.items():
                    if now - start >= 5000 or now < start:
                        self._flush(owl)
                if not self._pending:
                    if self._closed:
                        return
                    self._condition.wait(5 if self._since else None)
                    continue
                span = self._pending.popleft()
            # A missing receipt must never turn a completed desktop action into an error or retry it.
            for attempt in range(2):
                try:
                    self._report(*span)
                    break
                except Exception:
                    if attempt:
                        log.warning("Cloud desktop work receipt unavailable")

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify()
        if self._sender:
            self._sender.join(timeout=5)
