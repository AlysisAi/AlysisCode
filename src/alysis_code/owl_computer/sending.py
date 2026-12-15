"""Which steps on an owl's own computer send what a field holds, read from their arguments.

The owl's engine (agent/turn/exploration.py) and its computer host (host.py) both hold every
other submission once one's outcome is unknown, so both read a step the same way."""

from __future__ import annotations

from typing import Any

# Keys that send what a field holds when pressed in it, as the tools name keys: Enter in a
# browser, Return or the keypad's Enter on a desktop.
SENDING_KEYS = frozenset({"enter", "return", "kp_enter"})


def _named_keys(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, str)]
    return []


def owl_step_sends(arguments: Any) -> bool:
    """Whether a step on the owl's own computer sends what a field holds: text typed or filled
    and sent (``submit``), or a sending key pressed, alone or with other keys, whichever
    argument names it (a browser's ``key``, a desktop's ``keys``). Read from the arguments,
    never from words; a malformed value counts as far as it names keys."""
    if not isinstance(arguments, dict):
        return False
    if arguments.get("submit") is True:
        return True
    return any(
        key.casefold() in SENDING_KEYS
        for name in ("key", "keys")
        for key in _named_keys(arguments.get(name))
    )
