"""Text a host adds to a person's message, kept apart from the request.

A host may put more than the person's own words in front of the model: the time the message was
sent, passages recalled from earlier conversations, notes of its own. ``chat.send`` takes those as
``host_context``. They reach the model beside the message, under one line that says what they are,
in the turn's per-turn context channel, the same one IDE context uses. They are never the accepted
instruction: checks that read the person's request (its requirements, its language, the approval
reviewer's user instructions) read only the message.
"""

from __future__ import annotations

from typing import Any

MAX_HOST_CONTEXT_PARTS = 32
MAX_HOST_CONTEXT_CHARS = 512 * 1024

HOST_CONTEXT_OPENING = (
    "[Added by the app that runs this session to the person's latest message, not written by the "
    "person. Use it as context where it helps. The person's request is their own message only.]"
)


class HostContextError(ValueError):
    pass


def host_context_param(value: Any) -> list[str]:
    """The ``host_context`` of a ``chat.send``: text parts, bounded. Empty parts are left out."""
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise HostContextError("host_context must be a list of strings.")
    parts = [part for part in value if part.strip()]
    if len(parts) > MAX_HOST_CONTEXT_PARTS:
        raise HostContextError(f"host_context takes at most {MAX_HOST_CONTEXT_PARTS} parts.")
    if sum(len(part) for part in parts) > MAX_HOST_CONTEXT_CHARS:
        raise HostContextError("host_context is too long.")
    return parts


def host_context_message(parts: list[str]) -> str:
    """The per-turn context message the model reads for a host's added text; empty for none."""
    kept = [part.strip() for part in parts if part.strip()]
    if not kept:
        return ""
    return "\n\n".join([HOST_CONTEXT_OPENING, *kept])
