"""What the CLI calls the four permission modes: the desktop app's names.

One person uses both, so one mode has one name. The engine's own names (``review``, ``auto``)
stay valid wherever a mode is typed, and so do the names the CLI used before.
"""

from __future__ import annotations

import unicodedata

# What every chat and run starts in unless ``--mode`` says otherwise, as in the desktop app.
DEFAULT_PERMISSION_MODE = "auto"

PERMISSION_MODE_LABELS = {
    "readonly": "Read only",
    "review": "Ask first",
    "auto": "Ask if risky",
    "fullaccess": "Full access",
}

PERMISSION_MODE_DETAILS = {
    "readonly": "Inspects files without changing them; runs no commands.",
    "review": "Asks before file edits and most commands. Commands run in the sandbox.",
    "auto": "Acts on its own and asks before risky actions. Commands run in the sandbox.",
    "fullaccess": (
        "Acts without asking, changes to other services and deletions included. Commands run "
        "without the sandbox. For this chat only."
    ),
}

FULL_ACCESS_WARNING = (
    "Full access acts without asking, changes to other services and deletions included, and "
    "runs commands without the sandbox. For this chat only."
)

_SPOKEN = {
    "safe": "review",
    "fast": "auto",
    "read": "readonly",
    "ro": "readonly",
    "full": "fullaccess",
    # The order of the numbered list.
    "1": "review",
    "2": "auto",
    "3": "readonly",
    "4": "fullaccess",
}


def _key(text: object) -> str:
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


_MODES_BY_KEY = {
    **{_key(mode): mode for mode in PERMISSION_MODE_LABELS},
    **{_key(label): mode for mode, label in PERMISSION_MODE_LABELS.items()},
    **_SPOKEN,
}


def permission_mode_label(mode: object) -> str:
    normalized = str(mode or "").strip().lower()
    return PERMISSION_MODE_LABELS.get(normalized, normalized or "unknown")


def approval_reason_text(reason: object) -> str:
    """Why a card is open, in the words the person sees elsewhere.

    For an ordinary request in ``review`` the engine's reason only restates the mode by its
    internal name. Every other reason says something about this action and is kept, as a
    whole sentence.
    """

    text = str(reason or "").strip()
    if text.startswith("review mode requires confirmation"):
        return f"{PERMISSION_MODE_LABELS['review']} asks before this."
    if not text:
        return ""
    text = text[0].upper() + text[1:]
    return text if unicodedata.category(text[-1]) == "Po" else f"{text}."


def permission_mode_from_text(text: object) -> str | None:
    """The mode a person means by ``text``, however it is spaced, cased or hyphenated."""

    return _MODES_BY_KEY.get(_key(text))


__all__ = [
    "DEFAULT_PERMISSION_MODE",
    "FULL_ACCESS_WARNING",
    "PERMISSION_MODE_DETAILS",
    "PERMISSION_MODE_LABELS",
    "approval_reason_text",
    "permission_mode_from_text",
    "permission_mode_label",
]
