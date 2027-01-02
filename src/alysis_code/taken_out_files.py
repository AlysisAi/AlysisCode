"""Files the person took out of a message before sending it again.

A message that was stopped or failed can be sent again without some of its files. The desktop
app then records in the chat's log which attachments it took out. Whatever the earlier tries
at that message brought into the conversation (the file's text, pictures of its pages, the
path of its copy, what tools read in it, a reply that quotes it) must not reach the model
again, so their part of the log leaves the conversation as the model sees it. What the person
added in words while such a try was running stays. The log itself keeps everything, and the
person still sees the chat as it was.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

FILES_TAKEN_OUT_EVENT = "files_taken_out"
# The line with which the desktop app names the saved copy of an attached file in its message.
_ATTACHMENT_LINE = "Attachment snapshot: "
# These describe the session, not what was said in it.
_SESSION_EVENTS = frozenset({"session_start", "session_setting_changed"})


def _lines_of(payload: Any) -> set[str]:
    references = payload.get("attachments") if isinstance(payload, Mapping) else None
    if not isinstance(references, list):
        return set()
    return {f"{_ATTACHMENT_LINE}{item}" for item in references if isinstance(item, str) and item}


def first_try_with(events: Sequence[Any], payload: Any) -> int | None:
    """Where the first message with one of the files in ``payload`` stands in ``events``.

    A file keeps its reference in every further try at its message, and the same file attached
    to another message has one of its own. The message sent again is always the chat's last, so
    everything from there on belongs to the tries before it.
    """
    lines = _lines_of(payload)
    for index, event in enumerate(events):
        if not isinstance(event, Mapping) or event.get("type") != "user_message":
            continue
        message = event.get("payload")
        content = message.get("content") if isinstance(message, Mapping) else None
        if isinstance(content, str) and not lines.isdisjoint(content.split("\n")):
            return index
    return None


def _still_said(event: Any, lines: set[str]) -> Any | None:
    """What stays of an event from a try whose files were taken out."""
    kind = event.get("type") if isinstance(event, Mapping) else None
    if kind in _SESSION_EVENTS:
        return event
    payload = event.get("payload") if kind == "steer_message_delivered" else None
    messages = payload.get("messages") if isinstance(payload, Mapping) else None
    if not isinstance(messages, list):
        return None
    words = [
        text for text in messages if isinstance(text, str) and lines.isdisjoint(text.split("\n"))
    ]
    return {**event, "payload": {**payload, "messages": words}} if words else None


def without_files_taken_out(events: Iterable[Any]) -> list[Any]:
    """The log's events that still belong to the conversation the model sees."""
    kept: list[Any] = []
    for event in events:
        if not isinstance(event, Mapping) or event.get("type") != FILES_TAKEN_OUT_EVENT:
            kept.append(event)
            continue
        start = first_try_with(kept, event.get("payload"))
        if start is not None:
            lines = _lines_of(event.get("payload"))
            stays = (_still_said(item, lines) for item in kept[start:])
            kept[start:] = [item for item in stays if item is not None]
    return kept


def _written_at(event: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(event.get("ts"))).timestamp()
    except (AttributeError, ValueError, OverflowError, OSError):
        return None


def left_the_conversation(events: Iterable[Any]) -> Callable[[Path], bool]:
    """Whether a file the session stored belongs to a part that left the conversation.

    Long tool results, older messages and summaries are kept as files beside the log. Those
    written during a try whose files were taken out, or before the conversation was cleared,
    stay on disk like the log, but the tools that search and read them must not bring them back.
    """
    periods: list[tuple[float, float]] = []
    kept: list[Any] = []
    for event in events:
        kind = event.get("type") if isinstance(event, Mapping) else None
        if kind == "conversation_cleared":
            start: float | None = float("-inf")
        elif kind == FILES_TAKEN_OUT_EVENT:
            first = first_try_with(kept, event.get("payload"))
            if first is None:
                continue
            start = _written_at(kept[first])
            del kept[first:]
        else:
            if kind == "user_message":
                kept.append(event)
            continue
        end = _written_at(event)
        if start is not None and end is not None:
            periods.append((start, end))

    def left(path: Path) -> bool:
        if not periods:
            return False
        try:
            written = path.stat().st_mtime
        except OSError:
            return False
        return any(start <= written <= end for start, end in periods)

    return left
