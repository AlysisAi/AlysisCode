"""Which documents an owl has read only up to some place, for the files it makes from them."""

from __future__ import annotations

from typing import Any

# A copy or a translation is about as long as what was read, and in few scripts much shorter. A
# summary is a small part of it.
_COPY_SHARE = 4


class HalfReadDocuments:
    """A model was given the first part of a contract and where to read on. It translated that
    part, saved it as the contract and said nothing of the eleven clauses that were missing."""

    def __init__(self) -> None:
        self._left: dict[tuple[str, str], dict[str, Any]] = {}
        self._told: set[tuple[tuple[str, str], str]] = set()

    def saw(self, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        """Take in the result of one document read."""
        if arguments.get("find") or arguments.get("compare_with"):
            return
        if result.get("status") not in {"read", "extracted"} or result.get("format") == "folder":
            return
        key = (str(result.get("source") or ""), str(result.get("inside") or ""))
        started = arguments.get("offset") or arguments.get("pages")
        if started and key not in self._left:
            return  # A place of its own choice, not a document read from the start.
        if offset := result.get("next_offset"):
            on = f"offset {offset}"
        elif pages := result.get("next_pages"):
            on = f"pages {pages}"
        else:
            self._left.pop(key, None)
            return
        read = self._left.get(key, {}).get("read", 0) + len(str(result.get("text") or ""))
        read += sum(len(str(page.get("content") or "")) for page in result.get("pages") or ())
        self._left[key] = {"on": on, "read": read}

    def missing_from(self, text: object) -> str | None:
        """Why a new file with this text may lack the rest of a document. Said once for a place."""
        if not isinstance(text, str):
            return None
        for key, left in self._left.items():
            told = (key, left["on"])
            if told in self._told or len(text) * _COPY_SHARE < left["read"]:
                continue
            self._told.add(told)
            name = " in ".join(filter(None, reversed(key)))
            return (
                f"Nothing was saved yet: {name} goes on after the part you read. If this file "
                f"should hold all of it, read on with {left['on']} until its end and then make "
                "the file with the whole text. If it needs only that part, say so in its summary "
                "and call this again."
            )
        return None
