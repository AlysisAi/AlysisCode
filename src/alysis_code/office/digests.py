"""Checking the digest that ties an edit to the content it was made for."""

from __future__ import annotations

from difflib import SequenceMatcher

# Enough characters of a digest to tell two texts of one file apart.
_SHOWN = 12


def shown_digest(digest: str) -> str:
    """The start of a digest, for each of a file's many texts.

    A model reads every one and writes them out again to change the texts. Whole ones took more
    room than most of the texts did.
    """
    return digest[:_SHOWN]


def require_digest(given: object, actual: str, name: str, changed: str) -> None:
    """Raise unless ``given`` is ``actual``; ``changed`` says what else a mismatch means.

    A model writes the digest out again from what it read. One with a few wrong characters can't
    belong to other content, so calling the file changed sent it in circles, copying the same
    slip after every new inspection.
    """
    if given == actual:
        return
    if isinstance(given, str) and len(given) >= _SHOWN and actual.startswith(given):
        return
    short = isinstance(given, str) and len(given) <= 2 * _SHOWN
    meant = shown_digest(actual) if short else actual
    slip = isinstance(given, str) and len(given) <= 2 * len(meant)
    # Digests of different content share about half their characters in order by chance.
    likely = 0.8 if short else 0.9
    if slip and SequenceMatcher(None, given, meant, autojunk=False).ratio() >= likely:
        raise ValueError(f"{name} was copied with a mistake; nothing changed. It is {meant}")
    raise ValueError(changed)
