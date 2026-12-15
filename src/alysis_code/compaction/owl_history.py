"""Source identities for owned Owl conversations, kept out of provider requests."""

from __future__ import annotations

from collections.abc import Callable
from copy import copy
from dataclasses import dataclass
from typing import Any

_Messages = list[dict[str, Any]]


@dataclass(frozen=True)
class PrivateToolStep:
    """Only local sizing may project the private reply before its single dispatch."""

    redacted: Callable[[_Messages], _Messages]
    local: Callable[[_Messages], _Messages]

    def __call__(self, history: _Messages) -> _Messages:
        # Prefix reuse and other provider operations see only durable placeholders.
        return self.redacted(history)


def before_owl_turn(engine: Any) -> Callable[[], None] | None:
    """Restore the previous projection if Stop follows a fold during this turn."""
    compactor = getattr(engine, "conversation_compactor", None)
    if getattr(compactor, "state", None) is None:
        return None

    # Folds replace the message list, summary and pins. Hold only references
    # to the current projection, without copying attachment data or reading logs.
    messages = list(engine.messages)
    state = copy(compactor.state)
    retention = compactor.owl_retention
    applied = compactor.compactions_applied

    def restore_fold() -> None:
        index = compactor.state.history_chunk_index
        if index <= state.history_chunk_index:
            return
        engine.messages[:] = messages
        # Already written audit chunks must never be reused.
        state.history_chunk_index = index
        compactor.state = state
        compactor.owl_retention = retention
        compactor.compactions_applied = applied

    return restore_fold


def pin_sources(message: dict[str, Any]) -> list[str | None]:
    """Host-only source IDs aligned with the committed excerpts. Legacy pins have none."""
    source = message.get("_owl_source")
    pins = source.get("pin_ids") if isinstance(source, dict) else None
    return pins if isinstance(pins, list) else []


def retained_history(
    before: list[dict[str, Any]], active: list[dict[str, Any]], revision: int
) -> dict[str, Any] | None:
    """The actual projection committed by this fold, including noncontiguous survivors.

    A tool-heavy fold can split a request from its answer. Carry the answer's turn
    across that cut so even a later fold can still identify it without matching text.
    """
    sources = [m["_owl_source"] for m in before if "_owl_source" in m]
    through = next((s["id"] for s in reversed(sources) if "id" in s), None)
    if not through:
        return None
    survivors = {id(m) for m in active}
    turn = None
    for message in before:
        source = message.get("_owl_source")
        if source and message["role"] == "user":
            turn = source.get("turn")
        elif turn and not source and message["role"] == "assistant" and id(message) in survivors:
            message["_owl_source"] = {"reply": turn}
    ids: dict[str, None] = {}
    replies: dict[str, None] = {}
    for message in active:
        source = message.get("_owl_source")
        if not source:
            continue
        if "id" in source:
            ids[source["id"]] = None
        ids.update(dict.fromkeys(source.get("history", [])))
        ids.update(dict.fromkeys(key for key in pin_sources(message) if isinstance(key, str)))
        if "reply" in source and message.get("content") and not message.get("tool_calls"):
            replies[source["reply"]] = None
    return {"revision": revision, "through": through, "ids": list(ids), "replies": list(replies)}
