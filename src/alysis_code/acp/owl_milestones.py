"""Transient Owls status based on the lifetime of an observed model request."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..ai_sources import AiSource

QUIET_SECONDS = 60
# A refused request is answered within this time, so a limit that still holds stays on show.
LIMIT_ANSWER_SECONDS = 3


@dataclass
class ModelWait:
    # The request until its first visible words, and the one whose answer is not complete yet.
    request: str | None = None
    open_request: str | None = None
    started: float = 0
    visible: bool = False
    # The last request ended after a long wait without one visible word.
    unanswered: bool = False
    # When the wait for the account's own limit of requests is over, while that is on show.
    limit_until: float | None = None

    def request_limit(
        self, payload: Mapping[str, Any], source: AiSource | None, now: float
    ) -> dict[str, Any] | None:
        """What a client can say while a model request waits for the account's own limit."""
        limit = payload.get("request_limit")
        if not limit or source is None or source.kind != "plan":
            return None
        from ..ai_sources import higher_plan_allows_more

        self.limit_until = now + payload["seconds"] + LIMIT_ANSWER_SECONDS
        return {"per": limit, "upgrade": higher_plan_allows_more(source, limit)}

    def limit_passed(self, now: float) -> bool:
        """Once, when the wait for the account's limit is over."""
        if self.limit_until is None or now < self.limit_until:
            return False
        self.limit_until = None
        return True

    def phase(self, request: str, phase: str, now: float) -> None:
        if phase == "started":
            self.request, self.open_request, self.started = request, request, now
            self.unanswered = False
            return
        if request == self.request and phase in {"output_started", "settled"}:
            self.unanswered = phase == "settled" and now - self.started >= QUIET_SECONDS
            self.request = None
        if request == self.open_request and phase == "settled":
            self.open_request = None

    def elapsed_update(self, now: float, *, ended: bool = False) -> int | None:
        """Seconds on entry, zero to clear the wait, None for no change."""
        elapsed = int(now - self.started)
        waiting = not ended and self.request is not None and elapsed >= QUIET_SECONDS
        if self.limit_until is not None and not ended:
            return None
        if waiting == self.visible:
            return None
        self.visible = waiting
        return elapsed if waiting else 0
