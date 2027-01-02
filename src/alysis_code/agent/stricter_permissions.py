"""A stricter Permissions choice that a running turn takes over.

A turn's tools are built for one mode: what they ask about and where commands run is part of them.
Looser permissions wait for the next message, as nothing is wrong with asking once more. Stricter
ones can't: the person expects them from the moment they choose them. So the turn refuses every
call it hasn't started yet, and takes the tools of the new mode before it asks the model again.

The host's thread only leaves the choice here. The turn's own thread rebuilds its tools.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..config import AppConfig
from ..sandbox_settings import (
    cfg_for_permission_mode,
    resolve_shell_sandbox_settings,
    stricter_sandbox_mode,
)
from ..subagents import _MODE_PERMISSIVENESS_RANK
from ..verify_gate import resolve_verify_sandbox_mode

NOT_STARTED = {
    "error_code": "permissions_changed",
    "error": (
        "Not started: the person has just chosen stricter Permissions. They hold from your next "
        "step on. Take this step again then if the request still needs it."
    ),
    "dispatched": False,
    "dispatch_state": "not_dispatched",
}


@dataclass(frozen=True, slots=True)
class StricterPermissions:
    mode: str
    apply: Callable[[Any, str], None]


def is_stricter(mode: str, than: str) -> bool:
    """Whether ``mode`` allows less than ``than``. An unknown mode counts as neither."""
    rank = _MODE_PERMISSIVENESS_RANK
    return mode in rank and than in rank and rank[mode] < rank[than]


def has_looser_sandbox(cfg: AppConfig, than: AppConfig) -> bool:
    """Whether the commands or checks of ``cfg`` are held less than those of ``than``."""
    pairs = (
        (resolve_shell_sandbox_settings(cfg).mode, resolve_shell_sandbox_settings(than).mode),
        (resolve_verify_sandbox_mode(cfg), resolve_verify_sandbox_mode(than)),
    )
    return any(stricter_sandbox_mode(mode, other) != mode for mode, other in pairs)


def _cfg_in_mode(session: Any, mode: str) -> Any:
    """The session's configuration once it has taken over the stricter ``mode``."""
    cfg = getattr(session, "cfg", None)
    if not isinstance(cfg, AppConfig):
        return cfg
    # The host set this process up for the mode the turn began in. After Full access that means
    # no sandbox, which every other mode has.
    return cfg_for_permission_mode(cfg, mode, over_environment=True)


def choose_stricter_permissions(session: Any, mode: str, apply: Callable[[Any, str], None]) -> bool:
    """Let the running turn of ``session`` go on in the stricter ``mode``.

    False when that isn't stricter than what the turn runs in, or when the session's tools were
    given from outside and can't be built again.
    """
    if getattr(session, "has_exclusive_tool_surface", False) or not is_stricter(
        mode, str(getattr(session, "mode", "") or "")
    ):
        return False
    session.stricter_permissions = StricterPermissions(mode, apply)
    coordinator = getattr(session, "subagent_coordinator", None)
    if coordinator is not None:
        # Until the turn has taken the choice over, no helper starts with what it allowed before.
        coordinator.stricter_choice_waits = lambda: session.stricter_permissions is not None
    return True


def stop_looser_helpers(session: Any, mode: str) -> None:
    """Stop the turn's helpers that may do more than ``mode`` allows.

    Their tools are never built again, so they would go on as before. The turn learns that they
    were stopped and can start them again."""
    coordinator = getattr(session, "subagent_coordinator", None)
    if coordinator is not None:
        coordinator.stop_looser_than(mode, _cfg_in_mode(session, mode))


def take_stricter_permissions(session: Any) -> bool:
    """Rebuild the session's tools for the choice that waits, if one does. Turn thread only.

    A failed rebuild leaves the choice in place and raises: the turn ends rather than going on
    with more than the person allows.
    """
    choice = getattr(session, "stricter_permissions", None)
    if choice is None:
        return False
    if is_stricter(choice.mode, str(getattr(session, "mode", "") or "")):
        previous = getattr(session, "cfg", None), getattr(session, "yes", False)
        session.cfg = _cfg_in_mode(session, choice.mode)
        # A client may have answered "Ask if risky" for the person in advance. The person has now
        # chosen what to be asked about.
        session.yes = False
        try:
            choice.apply(session, choice.mode)
        except BaseException:
            session.cfg, session.yes = previous
            raise
    if session.stricter_permissions is choice:
        session.stricter_permissions = None
    return True
