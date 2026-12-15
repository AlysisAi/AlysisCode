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
