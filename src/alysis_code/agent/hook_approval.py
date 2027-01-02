"""The answer a PreToolUse hook asks for with ``permissionDecision: "ask"``."""

from __future__ import annotations

import json
from typing import Any

from ..surface.types import ApprovalRequest

_PREVIEW_CHARS = 4_000


def hook_approval_refusal(
    *,
    surface: Any,
    non_interactive: bool,
    tool_name: str,
    tool_input: dict[str, Any],
    reason: str,
) -> str | None:
    """Ask the person about one tool call. None when it may run, else why it may not.

    The hook's owner wants a person's answer, so no earlier grant, reviewer or missing person
    stands in for it.
    """
    said = " ".join(str(reason or "").split())
    detail = f": {said}" if said else ""
    host_asks = any(
        getattr(place, "host_managed_approvals", False)
        for place in (surface, getattr(surface, "_parent_surface", None))
    )
    if non_interactive and not host_asks:
        return f"a hook asks for a person's approval, and nobody can be asked in this run{detail}"
    path = tool_input.get("path")
    command = tool_input.get("command")
    preview = json.dumps(tool_input, ensure_ascii=False, indent=2, default=str)
    request = ApprovalRequest(
        kind=tool_name,
        reason=f"Your hook asks for your approval{detail}",
        preview=preview[:_PREVIEW_CHARS],
        files=[path] if isinstance(path, str) and path else [],
        command=command if isinstance(command, str) and command else None,
        metadata={
            "tool": tool_name,
            "mandatory_explicit_approval": True,
            "always_ask_person": True,
        },
    )
    decision = surface.request_approval(request)
    if decision.allow:
        return None
    if decision.status == "expired":
        return f"a hook asked for approval, and nobody answered in time{detail}"
    if (decision.status or "").startswith("cancelled:"):
        # The stop closed the card. Kept as a no, it would turn the next message against the step.
        return f"a hook asked for approval, and the turn was stopped before anyone answered{detail}"
    return f"a hook asked for approval, and the person said no{detail}"
