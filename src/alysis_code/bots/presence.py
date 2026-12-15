"""Short display phrases for observed Owl turn activity."""

import json
import re
from itertools import takewhile
from urllib.parse import urlsplit

from ..owls_failures import diagnostic_text

THINKING_GRACE = 0.35


def web_phrase(name, data):
    """Keep URLs, free-form queries and personal details out of live status."""
    if name in {"web_search", "browser_search"}:
        topic = data.get("topic") or data.get("query")
        if isinstance(topic, str) and re.fullmatch(r"[A-Z][a-zA-Z-]{1,14}", topic):
            if not diagnostic_text(topic):
                return f"Searching the web for {topic}…"
    if name == "web_fetch" and (host := web_host(data)):
        return f"Reading {host}…"
    return None


def web_host(data):
    """Just a bounded public hostname, without paths, query strings or credentials."""
    try:
        host = data.get("host") or urlsplit(str(data.get("url", ""))).hostname
    except ValueError:
        return None
    if isinstance(host, str) and re.fullmatch(r"[a-z0-9.-]{1,26}\.[a-z]{2,6}", host):
        if not diagnostic_text(host) and len(host) <= 31:
            return host
    return None


def email_read(operation: str) -> bool:
    words = set(re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", "_", operation).casefold()))
    return bool(
        words & {"email", "emails", "mail", "inbox"}
        and words & {"read", "list", "get", "search", "fetch"}
    )


_ACTIONS = {
    "read_file": ("Reading a file", "Reading {count} files"),
    "read_bot_file": ("Reading a file", "Reading {count} files"),
    "computer_read_file": ("Reading a file", "Reading {count} files"),
    "save_file": ("Saving a file", "Saving {count} files"),
    "computer_save_file": ("Saving a file", "Saving {count} files"),
    "edit_document": ("Editing a document", "Editing documents"),
    "web_search": ("Searching the web", "Searching the web"),
    "browser_search": ("Searching the web", "Searching the web"),
    "web_fetch": ("Reading a web page", "Reading {count} web pages"),
    "browser_open": ("Opening a web page", "Opening {count} web pages"),
    "list_files": ("Looking through files", "Looking through files"),
    "search_history": ("Reading earlier messages", "Reading earlier messages"),
    "read_message": ("Reading earlier messages", "Reading earlier messages"),
    "read_working_note": ("Reading notes", "Reading notes"),
    "local_command": ("Running a command", "Running {count} commands"),
    "computer_run": ("Running a command", "Running {count} commands"),
}
_WORKING = ("Working", "Working")
_STATES = {
    "thinking": ("thinking", "Thinking"),
    "action_approval_requested": ("waiting", "Waiting for your OK"),
    "local_computer_waiting": ("waiting", "Waiting for your OK"),
    "clarification_requested": ("waiting", "Waiting for your answer"),
    "completed": ("done", "Done"),
    "failed": ("blocked", "Couldn’t finish"),
    "interrupted": ("blocked", "Interrupted"),
    "cancelled": ("idle", "Stopped"),
}
_TERMINAL = frozenset({"completed", "failed", "interrupted", "cancelled"})


def project(db, task_id, kind, data, now):
    """Derive a status from a real Owl event in the same store transaction."""
    if kind not in _STATES and kind != "tool_started":
        return None
    latest = db.execute(
        "SELECT data FROM events WHERE task_id=? AND kind='presence' ORDER BY seq DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    previous = json.loads(latest[0]) if latest is not None else {}
    running = db.execute(
        "SELECT created_at FROM events WHERE task_id=? AND kind='running' ORDER BY seq LIMIT 1",
        (task_id,),
    ).fetchone()
    if kind in _TERMINAL and not previous and not running:
        # A queued or synthetic task may settle without ever having been active.
        return None
    start = previous.get("started_at", running[0] if running else now)
    step_count = db.execute(
        "SELECT count(*) FROM events WHERE task_id=? AND kind='tool_started'", (task_id,)
    ).fetchone()[0]
    if kind == "tool_started":
        action = _ACTIONS.get(data.get("name"), _WORKING)
        recent = db.execute(
            "SELECT kind,data FROM events WHERE task_id=? AND kind IN "
            "('tool_started','running','action_approval_requested','clarification_requested') "
            "ORDER BY seq DESC LIMIT 99",
            (task_id,),
        )
        count = sum(
            1
            for _ in takewhile(
                lambda row: (
                    row[0] == "tool_started"
                    and _ACTIONS.get(json.loads(row[1]).get("name"), _WORKING) == action
                ),
                recent,
            )
        )
        state = "working"
        text = web_phrase(data.get("name"), data) or action[min(count, 2) - 1].format(count=count)
        app = data.get("app_action") or {}
        if app.get("effect") == "read" and email_read(app.get("operation", "")):
            text = "Reading your email"
        if previous.get("text") == text:
            return None
    else:
        state, text = _STATES[kind]
        if previous.get("text") == text or kind == "thinking" and previous:
            return None
    return {"state": state, "text": text, "step_count": step_count, "started_at": start}
