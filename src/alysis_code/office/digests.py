"""Checking the digest that ties an edit to the content it was made for."""

from __future__ import annotations

from difflib import SequenceMatcher


def require_digest(given: object, actual: str, name: str, changed: str) -> None:
    """Raise unless ``given`` is ``actual``; ``changed`` says what else a mismatch means.

    A model writes the digest out again from what it read. One with a few wrong characters can't
    belong to other content, so calling the file changed sent it in circles, copying the same
    slip after every new inspection.
    """
    if given == actual:
        return
    slip = isinstance(given, str) and len(given) <= 2 * len(actual)
    # Digests of different content share about half their characters in order by chance.
    if slip and SequenceMatcher(None, given, actual, autojunk=False).ratio() >= 0.9:
        raise ValueError(f"{name} was copied with a mistake; nothing changed. It is {actual}")
    raise ValueError(changed)
