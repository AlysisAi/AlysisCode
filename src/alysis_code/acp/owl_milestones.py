"""Transient Owls status based on the lifetime of an observed model request."""

from __future__ import annotations

from dataclasses import dataclass

QUIET_SECONDS = 60


@dataclass
class ModelWait:
    request: str | None = None
    started: float = 0
    visible: bool = False

    def phase(self, request: str, phase: str, now: float) -> None:
        if phase == "started":
            self.request, self.started = request, now
        elif request == self.request and phase in {"output_started", "settled"}:
            self.request = None

    def elapsed_update(self, now: float, *, ended: bool = False) -> int | None:
        """Seconds on entry, zero to clear the wait, None for no change."""
        elapsed = int(now - self.started)
        waiting = not ended and self.request is not None and elapsed >= QUIET_SECONDS
        if waiting == self.visible:
            return None
        self.visible = waiting
        return elapsed if waiting else 0
