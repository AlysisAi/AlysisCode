"""Text a host adds to a person's message, kept apart from the request.

A host may put more than the person's own words in front of the model: the time the message was
sent, passages recalled from earlier conversations, notes of its own. ``chat.send`` takes those as
``host_context``. They reach the model beside the message, under one line that says what they are,
in the turn's per-turn context channel, the same one IDE context uses. They are never the accepted
instruction: checks that read the person's request (its requirements, its language, the approval
reviewer's user instructions) read only the message.
"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

MAX_HOST_CONTEXT_PARTS = 32
MAX_HOST_CONTEXT_CHARS = 512 * 1024

HOST_CONTEXT_OPENING = (
    "[Added by the app that runs this session to the person's message below, not written by the "
    "person. Use it as context where it helps. The person's request is their own message only.]"
)


# Once sent, a turn's added context stays in the conversation where it was sent, so the next
# request starts with exactly what the last one did and the provider can reuse its cache. Each
# part carries a short label. A part the conversation already holds is not repeated: the next
# message names its label instead, so only what the app added to this message applies to it.
# What speaks of one message alone (its time) stays with that message and has no label. As soon as
# something else that stayed is no longer said, all of it goes and the new message brings what holds
# now: a request never holds an outdated setting.
HOST_CONTEXT_EARLIER = (
    "Unchanged from an earlier message, these parts apply to this one too: {labels}."
)
# Set on a kept context message: digests of the labelled parts it holds. Never sent to a provider.
TURN_CONTEXT_PARTS_KEY = "alysis_turn_context_parts"


@dataclass(frozen=True)
class KeptTurnContext:
    """A turn's added context as it joins the conversation, and what it said in full."""

    content: str
    parts: tuple[str, ...]
    full: str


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


def context_part_digest(part: str) -> str:
    text = " ".join(unicodedata.normalize("NFC", part).split())
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def kept_context_digests(messages: Iterable[Any]) -> set[str]:
    """The added-context parts the conversation still holds (a summary drops the older ones)."""
    held: set[str] = set()
    for message in messages:
        parts = message.get(TURN_CONTEXT_PARTS_KEY) if isinstance(message, dict) else None
        if isinstance(parts, list):
            held.update(part for part in parts if isinstance(part, str))
    return held


def drop_outdated_context(messages: list[Any], parts: Iterable[str]) -> bool:
    """Take the context earlier messages kept out of ``messages`` when it holds a part that isn't
    among ``parts``, what the host says now. Whether it was taken out."""
    if kept_context_digests(messages) <= {context_part_digest(part) for part in parts}:
        return False
    forget_kept_context(messages)
    return True


def forget_kept_context(messages: list[Any]) -> None:
    messages[:] = [
        message
        for message in messages
        if not (isinstance(message, dict) and TURN_CONTEXT_PARTS_KEY in message)
    ]


def kept_turn_context(
    parts: list[str], held: set[str], moments: Iterable[str] = ()
) -> KeptTurnContext | None:
    """The context message this turn adds to the conversation: the parts it does not hold yet,
    each with its label, the labels of those it holds that apply again, and what is said of this
    message alone (``moments``).

    ``None`` when the host added nothing.
    """
    kept = [part.strip() for part in parts if part.strip()]
    alone = [part.strip() for part in moments if part.strip()]
    if not kept and not alone:
        return None
    digests = list(dict.fromkeys(context_part_digest(part) for part in kept))
    texts = {context_part_digest(part): part for part in reversed(kept)}
    repeated = [digest for digest in digests if digest in held]
    new = [digest for digest in digests if digest not in held]
    lines = [HOST_CONTEXT_OPENING]
    if repeated:
        labels = ", ".join(_label(digest) for digest in repeated)
        lines.append(HOST_CONTEXT_EARLIER.format(labels=labels))
    lines.extend(f"{_label(digest)}\n{texts[digest]}" for digest in new)
    lines.extend(alone)
    return KeptTurnContext(
        content="\n\n".join(lines),
        parts=tuple(new),
        full="\n\n".join([HOST_CONTEXT_OPENING, *kept, *alone]),
    )


def _label(digest: str) -> str:
    return f"[context {digest[:8]}]"
