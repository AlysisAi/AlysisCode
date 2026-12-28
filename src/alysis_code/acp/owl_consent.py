"""Persist a hash of a decision's exact eligible action, scoped to one owl."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..ide.protocol import REDACTED_PRIVATE_KEY, REDACTED_VALUE


def consent_key(owl_id: str, payload: dict[str, Any]) -> str | None:
    action, scope = payload.get("action"), payload.get("scope")
    if isinstance(action, dict) and action.get("kind") == "mcp":
        return _tool_key(owl_id, payload)
    project, policy = payload.get("project_fingerprint"), payload.get("policy_fingerprint")
    metadata = payload.get("metadata") or {}
    if (
        payload.get("allow_for_session_supported") is not True
        or payload.get("destructive") is True
        or not isinstance(project, str)
        or not project
        or not isinstance(policy, str)
        or not policy
        or any(
            metadata.get(flag) is True
            for flag in (
                "destructive",
                "owl_file_replace",
                "mandatory_explicit_approval",
                "always_ask_person",
            )
        )
        or not isinstance(action, dict)
        or action.get("destructive") is not False
        or not isinstance(scope, dict)
        or scope.get("type")
        not in {"exact_file_set", "exact_command_hash", "exact_verify_command_set"}
        or str(action.get("kind") or "").startswith(("mcp", "computer", "browser", "custom_tool"))
    ):
        return None
    data = json.dumps(
        [
            owl_id,
            project,
            policy,
            payload.get("version"),
            action,
            scope,
        ],
        sort_keys=True,
        ensure_ascii=False,
    )
    # The display binding can hide distinct values behind the same protocol marker.
    if REDACTED_VALUE in data or REDACTED_PRIVATE_KEY in data:
        return None
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


#: Marks on a tool call that rule out a saved answer: it asks before every call (the tool says it
#: asks, or it belongs to a connection the engine can't verify), it can't be undone, or its own
#: server or the person said it must never be remembered.
_FRESH_EVERY_TIME = (
    "destructive",
    "mandatory_explicit_approval",
    "always_ask_person",
    "allow_for_session_disabled",
    "unverified_connector",
)


#: The host's own steps whose card shows what the call carries, for the person to read each time
#: (owl_decisions.approval_card): a routine, a memory change, work for another owl, a new owl.
_REVIEWED_HOST_STEPS = frozenset({"trigger", "memory_update", "create_bot", "coordinate_bots"})


def _tool_key(owl_id: str, payload: dict[str, Any]) -> str | None:
    """An "Always allow" for one tool of one server: that owl's later calls of the same tool, in the
    same approval mode, run without asking, whatever their arguments. A call through a server's
    call-through tool counts as the tool it names, never as the door itself. The folder takes no
    part: a tool's call isn't tied to it, and every run of a routine works in a folder of its own."""
    action, metadata = payload.get("action"), payload.get("metadata") or {}
    policy = payload.get("policy_fingerprint")
    identity = action.get("tool_identity") if isinstance(action, dict) else None
    if (
        not isinstance(action, dict)
        or not isinstance(metadata, dict)
        or not isinstance(identity, dict)
        or payload.get("destructive") is True
        or action.get("destructive") is not False
        or any(metadata.get(flag) is True for flag in _FRESH_EVERY_TIME)
        or metadata.get("connector_effect") == "asks"
        or "owl_schedule_preview" in metadata
        or (
            identity.get("mcp_server_id") == "agents"
            and (
                metadata.get("host_mcp_tool") in _REVIEWED_HOST_STEPS
                or identity.get("mcp_called_tool") in _REVIEWED_HOST_STEPS
            )
        )
        or not isinstance(policy, str)
        or not policy
        or not isinstance(identity.get("mcp_server_id"), str)
        or not isinstance(identity.get("mcp_tool_id"), str)
        or (metadata.get("mcp_call_through") is True and not identity.get("mcp_called_tool"))
    ):
        return None
    data = json.dumps(
        [owl_id, "tool", policy, payload.get("version"), action.get("command"), identity],
        sort_keys=True,
        ensure_ascii=False,
    )
    if REDACTED_VALUE in data or REDACTED_PRIVATE_KEY in data:
        return None
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class OwlConsent:
    def __init__(self, path: Path) -> None:
        self.path = path

    def contains(self, key: str) -> bool:
        if not self.path.is_file():
            return False
        try:
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db:
                return (
                    db.execute("SELECT 1 FROM consent WHERE fingerprint = ?", (key,)).fetchone()
                    is not None
                )
        except sqlite3.Error:
            return False

    def save(self, key: str) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=0.1)) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS consent (fingerprint TEXT PRIMARY KEY NOT NULL)"
                )
                db.execute("INSERT OR IGNORE INTO consent VALUES (?)", (key,))
            return True
        except (OSError, sqlite3.Error):
            return False
