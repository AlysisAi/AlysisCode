"""The words for an approval in a terminal: a card's title and the lines about its answer.

Titles are the desktop app's (``approvalPresentation.ts``), so one action has one name in
both. Nothing here decides anything; it only turns the engine's names into a person's.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_TITLES = {
    "shell_run": "Run a command",
    "shell_background": "Run a command",
    "verify_run": "Run checks",
    "sandbox_access": "Sandbox access",
    "fs_read": "Read a file",
    "file_metadata": "Read a file",
    "fs_edit": "Edit a file",
    "git_apply_patch": "Edit files",
    "fs_mkdir": "Create a folder",
    "fs_move": "Move a file",
    "fs_copy": "Copy a file",
    "image_generate": "Create an image",
    "mcp": "Use a tool",
    "draft": "Send a message",
    "persona_switch": "Switch persona",
    "workspace_trust": "Trust this project's plugin settings",
    "workspace_preview_lan": "Share a preview on your network",
}
_REVIEW_LEADS = {
    "allow": "Approved for you",
    "deny": "Not approved",
    "ask_person": "Asking you",
}
# The access and the command that uses it are two decisions. Naming the first one keeps
# "approved" from reading as a yes to the command, which may still be asked about.
_ACCESS_REVIEW_LEADS = {
    "allow": "Sandbox access approved for you",
    "deny": "Sandbox access not approved",
    "ask_person": "Asking you about sandbox access",
}
_NEW_FILE = re.compile(r"^@@ -0,0 ", re.MULTILINE)
_ERROR_CODE = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)+")


def approval_title(kind: object, *, files: Sequence[str] = (), preview: str = "") -> str:
    """What a card asks for, in a few plain words."""

    name = str(kind or "").strip()
    several = len(files) > 1
    if name.startswith("custom_tool_run:"):
        return "Run custom tool"
    if name.startswith("browser_"):
        return "Use a website"
    if name == "fs_delete":
        return "Delete files" if several else "Delete a file"
    if name in {"fs_write", "fs_edit"} and several:
        return "Edit files"
    if name == "fs_write":
        return "Create a file" if _NEW_FILE.search(preview) else "Edit a file"
    if name in _TITLES:
        return _TITLES[name]
    from ..ide.activity_events import tool_title

    return tool_title(name) or "Permission"


def approval_review_line(outcome: str, subject: str, reason: str = "", *, kind: str = "") -> str:
    """One readable line for an approval the reviewer answered instead of a person."""

    leads = _ACCESS_REVIEW_LEADS if kind == "sandbox_access" else _REVIEW_LEADS
    # A request without a command is announced by its kind, which is an engine name.
    named = approval_title(subject) if kind and subject == kind else subject
    line = f"{leads.get(outcome, 'Reviewed')}: {named}"
    return f"{line} - {reason}" if reason else line


def failure_detail(error: object, *, declined: bool = False) -> str:
    """What a failed step says after its name, or ``""`` when the name already says it all."""

    text = str(error or "").strip()
    if declined and text.startswith("User declined"):
        return ""
    return text.replace("_", " ") if _ERROR_CODE.fullmatch(text) else text


__all__ = ["approval_review_line", "approval_title", "failure_detail"]
