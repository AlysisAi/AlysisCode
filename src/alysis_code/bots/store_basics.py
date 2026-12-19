"""The few store names the owl's computer code shares with old Owls' store.

The computer, browser and workspace modules raise and catch these, and New Owls runs those
modules with its own state in place of old Owls' store (``owl_computer/state.py``). Keeping the
names here lets them do so without importing ``store.py``, which pulls in nearly all of old Owls.
``store.py`` imports them from here, so old Owls sees the very same classes.
"""

from __future__ import annotations

import json
from typing import Any

# The task states in which a task still holds its computer.
ACTIVE = ("queued", "running", "waiting", "cancelling")


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class LimitReached(Exception):
    pass


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
