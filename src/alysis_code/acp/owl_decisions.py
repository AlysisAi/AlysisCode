"""A negotiated Owls decision keeps the engine job suspended until the person answers."""

from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

from ..agent.owl_team import owl_target
from ..agent.tool_definition import ToolDef
from ..bots.owl_language import normalized
from ..ide.protocol import redact_secrets
from ..owls_failures import display_name
from ..person_request import schedule_target_matches
from ..user_questions import MAX_ANSWER_CHARS, UserQuestionBroker
from .owl_first_run import OwlFirstRun
from .owl_text import screened_prose
from .owl_turn import _public_text

QUESTION_TOOL = "ask_owl_question"
DECISION_TIMEOUT = 30 * 60
DECISION_GUIDANCE = (
    "Use the decision-card tool for consequential choices with two to four clear options that are "
    "the person's to make. A choice they left to you is yours: make it. A tool step that needs "
    "their approval shows them its own card with exactly what it will do, and they agree or say no "
    "there. So call the tool with what you chose, and never ask about that step first, on a "
    "decision card or in prose. "
    "Use it in place of generic widgets for those choices. Before creating or changing scheduled "
    "work, check that the user or a relevant saved preference supplied the time or delegated the "
    "choice. A day alone leaves the time open. In that case, offer a few suitable times on one card "
    "and wait for the answer before setting anything. Ask open-ended questions in plain chat. "
    "For advice or a draft, describe the proposed timing without setting anything up. When the "
    "person wants a review card and trigger supports action=review, call it with when=schedule "
    "and the complete routine. This opens a review, and only the person can choose to create it. "
    "Do not duplicate that review with another question. A refusal ends the request. "
    "A chat reaction does not authorize an action. For an outgoing message, supply the verified "
    "recipients and exact body to the connected sending action. The engine presents the draft "
    "and waits before sending. Use that review instead of asking for permission in prose, "
    "saving a separate mailbox draft, or sending through another interface. If the person "
    "explicitly needs an app and its tools are absent, check the live connection before replying."
)
FIRST_RUN_CARD_GUIDANCE = (
    "When setup is active and the person only greets you or invites you to get started, use "
    "ask_owl_question before writing any chat reply. Set onboarding to true. Put the short "
    "greeting with your name in greeting, and ask one useful starter question with choices "
    "in their language. The card provides the open choice. A starter preference does not "
    "need to be consequential. If the person already asks you to do or answer something, "
    "skip setup and deal with their request."
)


def unverified_connector_review(
    arguments: dict[str, Any], destructive: bool
) -> tuple[str, dict[str, Any]]:
    """An opaque external action needs a fresh review of its entire input."""
    from ..agent.errors import AgentRuntimeError

    # A redacted or truncated preview cannot authorize the hidden operation.
    reviewed = redact_secrets(arguments)
    preview = json.dumps(reviewed, ensure_ascii=False, indent=2)
    if reviewed != arguments or len(preview) > 8000:
        raise AgentRuntimeError(
            "The connector arguments cannot be fully reviewed.",
            result_payload={
                "error_code": "approval_denied_by_policy",
                "dispatch_state": "not_dispatched",
            },
        )
    # Freeze nested values across the wait for a person. Send exactly the
    # arguments that went into the approval, even if the caller mutates its copy.
    return ("destructive" if destructive else "warning"), json.loads(preview)


def approval_arguments(payload: dict[str, Any], call: dict[str, Any]) -> dict[str, Any]:
    """The inputs bound to this approval, with secrets taken out."""
    metadata = payload.get("metadata") or {}
    # A previous tool event may describe different inputs. An opaque action
    # must display the exact arguments bound to this specific approval.
    arguments = None if metadata.get("unverified_connector") is True else call.get("rawInput")
    if not isinstance(arguments, dict):
        # The tool's own event cuts long inputs short, and then the preview has them whole: after
        # "args:", or right under the tool's full name.
        preview = str(payload.get("preview") or "")
        _, marked, source = preview.rpartition("\nargs:\n")
        if not marked and preview.startswith("mcp__"):
            source = preview.partition("\n")[2]
        if source:
            try:
                arguments = json.loads(source)
            except ValueError:
                arguments = None
    return redact_secrets(arguments) if isinstance(arguments, dict) else {}


def approval_card(
    payload: dict[str, Any], call: dict[str, Any], *, owl_names: dict[str, str] | None = None
) -> dict[str, Any]:
    metadata = payload.get("metadata") or {}
    unverified = metadata.get("unverified_connector") is True
    arguments = approval_arguments(payload, call)
    app = display_name(str(metadata.get("mcp_server_title") or ""), "", structured=True)
    operation = _public_text(str(metadata.get("mcp_tool_title") or "")).strip()
    # The Engine bound the risk to this approval. A display name or tool ID
    # cannot change that decision when the card is projected.
    risk = metadata.get("connector_risk")
    selected_count = next(
        (
            len(value)
            for key, value in arguments.items()
            if (key == "ids" or key.endswith("_ids"))
            and isinstance(value, list)
            and value
            and all(type(item) in {str, int} for item in value)
        ),
        0,
    )
    files = _files(payload)
    named = {os.path.normpath(file) for file in files}
    scope = [
        _public_text(str(value)).strip()
        for key, value in arguments.items()
        if key in {"account", "target", "path", "label", "count", "limit", "name", "query"}
        and type(value) in {str, int}
        # The approval names its files itself, below.
        and not (key == "path" and os.path.normpath(str(value)) in named)
    ]
    scope = [value for value in scope if value and len(value.splitlines()) == 1]
    scope.extend(_public_text(file).strip() for file in files[:4])
    # Each thing is named once. Complete names are compared, never shortened or case-folded ones.
    scope = [value[:180] for value in dict.fromkeys(scope) if value]
    destructive = (
        risk == "destructive"
        or payload.get("destructive") is True
        # Also where the file is sensitive, which asks in a request of its own.
        or payload.get("approval_kind") == "fs_delete"
        or any(metadata.get(key) is True for key in ("destructive", "owl_file_replace"))
    )
    if unverified:
        operation = _public_text(str(metadata.get("mcp_tool_id") or "")).strip()
        app = app or _public_text(str(metadata.get("mcp_server_id") or "")).strip()
    if not unverified and metadata.get("mcp_server_id") == "agents":
        host_tool = metadata.get("host_mcp_tool")
        if host_tool == "trigger" and not destructive:
            if card := schedule_review(metadata.get("owl_schedule_preview")):
                return card
            if card := _routine_card(arguments, owl_names or {}):
                return card
        if host_tool == "memory_update" and arguments.get("action") in ("forget", "remove"):
            return _memory_removal(arguments)
        if not destructive and host_tool in ("create_bot", "coordinate_bots"):
            return _owl_approval(host_tool, arguments, owl_names or {})
    if not unverified and metadata.get("mcp_server_id") == "email":
        if card := _email_card(metadata.get("host_mcp_tool"), arguments):
            return card
    if not (app or operation or metadata.get("mcp_server_id")):
        if card := _file_card(payload, arguments, destructive=destructive, risk=risk):
            return card
    computer = call.get("kind") == "execute"
    if metadata.get("owl_file_replace") is True:
        title = _public_text(str(payload.get("preview") or "Replace the file?")).rstrip(" ?") + "?"
        action = "replace the file"
    else:
        # A destructive mark says the action can't be undone (sending, publishing, moving money,
        # deleting), never which of these it is: the card names the tool's own title and the
        # warning, and claims no deletion the tool didn't declare.
        action = "run the command" if computer else "take that action"
        title = operation.rstrip(" .?") if operation and len(operation.splitlines()) == 1 else ""
        if not title:
            title = (
                "Allow an action that can't be undone"
                if destructive
                else "Run this command on your computer"
                if computer
                else "Allow this change"
            )
        if destructive and selected_count:
            scope.insert(0, f"{selected_count} selected item{'s' if selected_count != 1 else ''}")
        if scope:
            title += " (" + ", ".join(scope) + ")"
        elif app:
            title += f" in {app}"
        title += "?"
    return {
        "title": title,
        "action": action,
        "details": [
            {"label": label, "value": value}
            for label, value in (
                ("App", app),
                ("Action", operation or title.rstrip("?")),
                ("Scope", " · ".join(scope)),
            )
            if value
        ],
        **_severity(destructive, risk),
        **(
            {"raw": {"request": json.dumps(arguments, ensure_ascii=False, indent=2)[:8000]}}
            if arguments
            else {}
        ),
    }


def _severity(destructive: bool, risk: Any) -> dict[str, str]:
    """How the card looks, and the warning under it."""
    if destructive:
        return {"intent": "destructive", "warning": "irreversible"}
    if risk == "public":
        return {"intent": "primary", "warning": "sharesData"}
    return {"intent": "warning", **({"warning": "security"} if risk == "security" else {})}


def _files(payload: dict[str, Any]) -> list[str]:
    """The files an approval is about, each once, as the Engine bound them to it."""
    files = payload.get("files")
    if not isinstance(files, list):
        return []
    return list(dict.fromkeys(file for file in files if isinstance(file, str) and file.strip()))


#: The Engine's own file steps as the person reads them: title, what they allow, and the step's own
#: id, which a client translates. First for one file, then for several.
_FILE_CHANGE = (
    ("Allow this file change?", "change this file", "fileChange"),
    ("Allow these file changes?", "change these files", "filesChange"),
)
#: Only a sensitive file asks before it is read.
_FILE_OPEN = (("Open this file?", "open this file", "fileOpen"),) * 2
_FILE_STEPS = {
    "fs_write": _FILE_CHANGE,
    "fs_edit": _FILE_CHANGE,
    "git_apply_patch": _FILE_CHANGE,
    "fs_delete": (
        ("Delete this file?", "delete this file", "fileDelete"),
        ("Delete these files?", "delete these files", "filesDelete"),
    ),
    "fs_move": (("Move this file?", "move this file", "fileMove"),) * 2,
    "fs_copy": (("Copy this file?", "copy this file", "fileCopy"),) * 2,
    "fs_mkdir": (("Create this folder?", "create this folder", "folderCreate"),) * 2,
    "fs_read": _FILE_OPEN,
    "asset_view": _FILE_OPEN,
    "artifact_check": _FILE_OPEN,
    "consumer_verification": _FILE_OPEN,
}
#: The names a card lists; the request under them has the rest.
_FILES_SHOWN = 20


def _file_card(
    payload: dict[str, Any], arguments: dict[str, Any], *, destructive: bool, risk: Any
) -> dict[str, Any] | None:
    """One of the Engine's own file steps: what it does, and the files the approval is bound to.

    The tool's input can spell the same file another way (another base folder, a leading dot), so
    the names come from the approval alone.
    """
    kind, metadata = payload.get("approval_kind"), payload.get("metadata") or {}
    steps = _FILE_STEPS.get(kind) if isinstance(kind, str) else None
    # One line each, and a name that can't be shown still counts.
    names = [" ".join(_public_text(file).split("\n")).strip() or "…" for file in _files(payload)]
    if steps is None or not names or metadata.get("owl_file_replace") is True:
        return None
    title, action, operation = steps[len(names) > 1]
    if kind in ("fs_move", "fs_copy") and len(names) == 2:
        details = [{"label": "From", "value": names[0]}, {"label": "To", "value": names[1]}]
    else:
        label = "Folder" if kind == "fs_mkdir" else "Files" if len(names) > 1 else "File"
        more = [f"+{len(names) - _FILES_SHOWN}"] if len(names) > _FILES_SHOWN else []
        details = [{"label": label, "value": "\n".join([*names[:_FILES_SHOWN], *more])}]
    return {
        "title": title,
        "action": action,
        "details": details,
        **_severity(destructive, risk),
        "raw": {
            "operationId": operation,
            **(
                {"request": json.dumps(arguments, ensure_ascii=False, indent=2)[:8000]}
                if arguments
                else {}
            ),
        },
    }


#: The host's Email steps as the person reads them: title, what they allow, and the step's own id,
#: which a client translates.
_EMAIL_STEPS = {
    "EMAIL_SEND_MESSAGE": ("Send this email?", "send this email", "emailSend"),
    "EMAIL_SAVE_DRAFT": ("Save this draft?", "save this draft", "emailDraft"),
    "EMAIL_MOVE_MESSAGES": ("Move these emails?", "move these emails", "emailMove"),
}
_MAIL_TRASH = ("Move these emails to the trash?", "move these emails to the trash", "emailTrash")


def _email_card(tool: Any, arguments: dict[str, Any]) -> dict[str, Any] | None:
    """Everything the person decides on: who gets the message, its subject, text and files."""
    step = _EMAIL_STEPS.get(tool) if isinstance(tool, str) else None
    if step is None:
        return None
    role = arguments.get("role")
    if tool == "EMAIL_MOVE_MESSAGES":
        uids = arguments.get("uids")
        if role == "trash":
            step = _MAIL_TRASH
        fields = (
            ("Emails", str(len(uids)) if isinstance(uids, list) else ""),
            ("From", arguments.get("mailbox") or ""),
            ("Folder", arguments.get("to") or ("" if role == "trash" else role) or ""),
        )
    else:
        fields = (
            ("From", arguments.get("account")),
            ("To", _listed(arguments.get("to"))),
            ("Cc", _listed(arguments.get("cc"))),
            ("Bcc", _listed(arguments.get("bcc"))),
            ("Subject", arguments.get("subject")),
            ("Message", arguments.get("text")),
            ("Formatted message", _formatted(arguments)),
            ("Attachments", _attached(arguments)),
        )
    title, action, operation = step
    return {
        "title": title,
        "action": action,
        "details": [
            {"label": label, "value": value}
            for label, raw in fields
            if isinstance(raw, str) and (value := _as_sent(raw))
        ],
        "intent": "warning",
        "raw": {"operationId": operation, "request": _email_request(arguments)},
    }


#: Characters nobody sees that can make a line read as another one: the ones that turn its direction.
_TURNS_TEXT = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _as_sent(value: str) -> str:
    """An outgoing message's own words, whatever they look like: the person answers for them, so a field that is sent is never
    left off the card. Only a secret is replaced, and a character that would hide something shows as one."""
    shown = "".join(
        "\ufffd"
        if char in _TURNS_TEXT or (unicodedata.category(char) == "Cc" and char not in "\n\r\t")
        else char
        for char in redact_secrets(value)
    ).strip()
    return shown or ("…" if value.strip() else "")


class _Reader(HTMLParser):
    """What a formatted message says, with where its links and pictures lead."""

    _LINES = frozenset(
        {"p", "div", "br", "li", "tr", "table", "blockquote", "hr", *(f"h{n}" for n in range(1, 7))}
    )
    _UNREAD = frozenset({"script", "style", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._links: list[str] = []
        self._unread = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = {name: value or "" for name, value in attrs}
        if tag in self._UNREAD:
            self._unread += 1
        if tag in self._LINES:
            self.parts.append("\n")
        if tag == "a":
            self._links.append(named.get("href", "").strip())
        if tag == "img":
            source = named.get("src", "").strip()
            told = [named.get("alt", "").strip(), "" if source.startswith("data:") else source]
            self.parts.append(f" [{' '.join(filter(None, told)) or '…'}] ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._UNREAD and self._unread:
            self._unread -= 1
        if tag in self._LINES:
            self.parts.append("\n")
        if tag == "a" and self._links and (link := self._links.pop()):
            self.parts.append(f" ({link})")

    def handle_data(self, data: str) -> None:
        if not self._unread:
            self.parts.append(re.sub(r"\s+", " ", data))


def _formatted(arguments: dict[str, Any]) -> str:
    """The formatted version of a message, which most mail apps show in place of the plain one: its words, unless they are
    the plain text's own. What can't be read is shown as it was written."""
    markup = arguments.get("html")
    if not isinstance(markup, str) or not markup.strip():
        return ""
    reader = _Reader()
    try:
        reader.feed(markup)
        reader.close()
    except (ValueError, AssertionError):
        return markup
    if reader._unread:
        return markup  # an element that never ends would hide everything after it
    lines = (" ".join(line.split()) for line in "".join(reader.parts).split("\n"))
    said = "\n".join(filter(None, lines))
    plain = arguments.get("text")
    if isinstance(plain, str) and said.split() == plain.split():
        return ""
    return said or markup


def _attached(arguments: dict[str, Any]) -> str:
    files, pictures = arguments.get("attachments"), arguments.get("inline_images")
    names = [
        re.split(r"[\\/]", item.rstrip("\\/"))[-1]
        for item in (files if isinstance(files, list) else [files])
        if isinstance(item, str)
    ]
    for picture in pictures if isinstance(pictures, list) else ():
        named = picture.get("filename") or picture.get("cid") if isinstance(picture, dict) else None
        names.append(str(named or "PNG"))
    return _listed(names)


def _email_request(arguments: dict[str, Any]) -> str:
    """Everything the step was called with, the short fields first: a cut, which always shows, only shortens the message."""
    long = ("text", "html", "inline_images")
    ordered = {
        **{key: value for key, value in arguments.items() if key not in long},
        **{key: arguments[key] for key in long if key in arguments},
    }
    request = json.dumps(ordered, ensure_ascii=False, indent=2)
    return request if len(request) <= 8000 else request[:7999] + "…"


def _listed(values: Any) -> str:
    values = values if isinstance(values, list) else [values]
    return ", ".join(item.strip() for item in values if isinstance(item, str) and item.strip())


def _memory_removal(arguments: dict[str, Any]) -> dict[str, Any]:
    """Show the match only during review. A receipt must not repeat a forgotten fact."""
    forget = arguments["action"] == "forget"
    scope = arguments.get("scope")
    if scope == "thread":
        where = "Only this conversation’s notes"
    elif forget:
        where = (
            "This owl’s notes and your shared profile"
            if scope == "everywhere"
            else "This conversation’s notes, this owl’s saved notes and your shared profile"
        )
    else:
        where = (
            "This owl’s saved notes"
            if scope == "everywhere"
            else "This conversation’s notes or this owl’s saved notes"
        )
    passage = arguments.get("old_text")
    match = _public_text(passage).strip() if isinstance(passage, str) else ""
    return {
        "title": "Forget matching memories?" if forget else "Remove this saved note?",
        "action": "forget matching memories" if forget else "remove this saved note",
        "details": [
            {"label": "Matching" if forget else "Note", "value": match or "Private text"},
            {"label": "Where", "value": where},
        ],
        "intent": "destructive",
        "warning": "irreversible",
        "raw": {"operationId": "memoryRemoval"},
    }


def schedule_review_action(parameters: Any) -> str | None:
    """Prefer the current host contract. Earlier hosts call the same check preview."""
    properties = parameters.get("properties") if isinstance(parameters, dict) else None
    action = properties.get("action") if isinstance(properties, dict) else None
    names = action.get("enum") if isinstance(action, dict) else None
    if not isinstance(names, list) or "create" not in names:
        return None
    return next((name for name in ("review", "preview") if name in names), None)


def schedule_review(
    preview: Any, *, arguments: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Only the host can supply a validated time and destination for a new schedule."""
    if not isinstance(preview, dict):
        return None

    def field(key: str) -> str:
        value = preview.get(key)
        if not isinstance(value, str) or _public_text(value).strip() != value.strip():
            return ""
        return value.strip()

    name, when, instructions = field("name"), field("when"), field("instructions")
    if not name or not when or not instructions:
        return None
    if arguments is not None:
        if not schedule_target_matches(arguments, preview):
            return None
        # A partial task or a different title would approve a different write.
        for key, displayed in (("name", name), ("instructions", instructions)):
            requested = arguments.get(key)
            if not isinstance(requested, str) or requested.strip() != displayed:
                return None
    owl, settings = field("owl"), field("settings")
    if ("forBotId" in preview and not owl) or ("settings" in preview and not settings):
        return None
    if preview.get("runOnStartup") is True:
        when += " · Also at startup"
    fields = [
        ("When", when),
        ("First run", field("nextRun")),
        ("Owl", owl),
        ("Runs on", "Cloud" if preview.get("cloud") is True else ""),
        ("Settings", settings),
        ("Task", instructions),
    ]
    return {
        "title": name,
        "action": "create this routine",
        "raw": {"operationId": "scheduleCreate"},
        "details": [{"label": label, "value": value} for label, value in fields if value],
        "intent": "warning",
    }


#: A routine's change as the person reads it: title, what they allow, and the step's own id, which a
#: client translates.
_ROUTINE_STEPS = {
    "create": ("Create this routine?", "create this routine", "routineCreate"),
    "update": ("Change this routine?", "change this routine", "routineChange"),
    "pause": ("Pause this routine?", "pause this routine", "routinePause"),
    "resume": ("Turn this routine back on?", "turn this routine back on", "routineResume"),
    "run_now": ("Run this routine now?", "run this routine now", "routineRun"),
}


#: Where a row stands: what a person looks for first, then every field not named here, then the task.
_ROUTINE_ROWS = {
    "name": -8,
    "for_bot_id": -7,
    "app": -6,
    "event": -5,
    "account": -4,
    "schedule": -3,
    "filter": -2,
    "event_config": -1,
    "instructions": 1,
}
_ROUTINE_LABELS = {"schedule": "When", "instructions": "Task", "for_bot_id": "Owl"}
_CONDITIONS = {"filter", "event_config", "webhook_event_types", "webhook_payload_filter"}
_CONDITION_LABELS = {"from": "From", "subject_contains": "Subject"}
#: The tool's own choices that don't read as words.
_CHOICES = {
    "run_on": {"maus": "usual computer", "box": "cloud computer"},
    "repeat": {"every_reset": "every reset"},
}


def _routine_card(arguments: dict[str, Any], owl_names: dict[str, str]) -> dict[str, Any] | None:
    """What a routine will do from now on: when it starts, for what, and with which task.

    A change holds only what changes. Each field it sends has a row, also one this list doesn't
    know, so nobody allows a change that the card doesn't name.
    """
    step = _ROUTINE_STEPS.get(str(arguments.get("action")))
    if step is None:
        return None
    changes = arguments["action"] == "update"
    # A blank field takes something away in a change; in a new routine it says nothing.
    sent = {
        key: value
        for key, value in arguments.items()
        if key not in ("action", "trigger_id", "when") and (changes or _holds(value))
    }
    details: list[tuple[str, str]] = []
    if arguments["action"] == "create" and not ({"schedule", "app"} & sent.keys()):
        details.append(("When", _setting(arguments.get("when")).replace("_", " ")))
    for key in sorted(sent, key=lambda key: _ROUTINE_ROWS.get(key, 0)):
        value, label = sent[key], _ROUTINE_LABELS.get(key) or _field_name(key)
        if not _holds(value):
            gone = key in _CONDITIONS or isinstance(value, (dict, list))
            details.append((label, "none" if gone else ""))
        elif key == "for_bot_id":
            owl = owl_names.get(owl_target(value, owl_names) or "")
            details.append((label, owl or "another owl"))
        elif key == "schedule":
            details.append((label, _schedule(value)))
        elif key in _CHOICES:
            details.append((label, _CHOICES[key].get(str(value)) or _setting(value)))
        elif key in ("filter", "event_config") and isinstance(value, dict):
            # These replace the whole condition, so a blank field in them is one that isn't there.
            details.extend(
                (_CONDITION_LABELS.get(name) or _field_name(name), _setting(item))
                for name, item in value.items()
                if _holds(item)
            )
        else:
            details.append((label, _setting(value)))
    title, action, operation = step
    return {
        "title": title,
        "action": action,
        "details": [{"label": label, "value": value or "—"} for label, value in details],
        "intent": "warning",
        "raw": {
            "operationId": operation,
            "request": json.dumps(arguments, ensure_ascii=False, indent=2)[:8000],
        },
    }


def _field_name(key: Any) -> str:
    return _public_text(str(key).replace("_", " ")).strip().capitalize()


def _holds(value: Any) -> bool:
    """Whether anything is set in it: a condition with only blank fields asks for nothing."""
    if isinstance(value, (dict, list)):
        return any(map(_holds, value.values() if isinstance(value, dict) else value))
    return value is not None and bool(str(value).strip())


def _setting(value: Any) -> str:
    """One setting in a line."""
    if isinstance(value, dict):
        return ", ".join(f"{_field_name(key)}: {_setting(item)}" for key, item in value.items())
    if isinstance(value, list):
        return ", ".join(filter(None, map(_setting, value)))
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "" if value is None else _public_text(str(value)).strip()


def _schedule(value: Any) -> str:
    """A time in a line. Its words speak for themselves; a number or a yes needs its name."""
    if not isinstance(value, dict):
        return _setting(value)
    parts = []
    for key, item in value.items():
        name = str(key).replace("_", " ")
        if item is True:
            parts.append(name)
        elif _holds(item):
            worded = isinstance(item, (str, list))
            parts.append(item if worded else f"{name} {_setting(item)}")
    return ", ".join(filter(None, map(_setting, parts)))


def _owl_approval(
    tool: str, arguments: dict[str, Any], owl_names: dict[str, str]
) -> dict[str, Any]:
    """Display names are from confirmed host results for this turn, never guessed from ids."""
    if tool == "create_bot":
        title, action = "Create a new owl?", "create this owl"
        fields = (("Name", "name"), ("Role", "role"), ("Instructions", "instructions"))
    else:
        targets = arguments.get("bot_ids")
        names = [
            owl_names.get(owl_target(item, owl_names) or "")
            for item in (targets if isinstance(targets, list) else [])
        ]
        title = (
            "Share this task with " + ", ".join(filter(None, names)) + "?"
            if names and all(names)
            else f"Share this task with {len(names)} owls?"
            if len(names) > 1
            else "Share this task with another owl?"
        )
        action = "share this task"
        fields = (("Task", "message"), ("Complete when", "done_when"))
    return {
        "title": title,
        "action": action,
        "details": [
            {"label": label, "value": value}
            for label, key in fields
            if isinstance(raw := arguments.get(key), str) and (value := _public_text(raw).strip())
        ],
        "intent": "warning",
        **({"warning": "sharesData"} if tool == "coordinate_bots" else {}),
    }


class OwlQuestions:
    def __init__(self, *, other_choice: str = "") -> None:
        self.broker = UserQuestionBroker(timeout_seconds=DECISION_TIMEOUT)
        self.cancelled = threading.Event()
        self.publish: Callable[[dict[str, Any]], None] | None = None
        self.first_run: OwlFirstRun | None = None
        self.screen_text: Callable[[str], str] | None = None
        self.other_choice = normalized(other_choice).rstrip(" .…")

    def begin(
        self,
        publish: Callable[[dict[str, Any]], None] | None,
        first_run: OwlFirstRun | None = None,
        *,
        screen_text: Callable[[str], str] | None = None,
    ) -> None:
        self.broker.reset()
        self.cancelled.clear()
        self.publish = publish
        self.first_run = first_run
        self.screen_text = screen_text

    def ask(self, args: dict[str, Any]) -> dict[str, Any]:
        publish = self.publish
        if publish is None or self.cancelled.is_set():
            return {"error": "A decision card is unavailable in this conversation."}
        question = self._card_text(args.get("question"), 240)
        description = self._card_text(args.get("description"), 400)
        options = args.get("options")
        if not question or len(question.splitlines()) != 1 or not isinstance(options, list):
            return {"error": "Write one short question with 2 to 4 distinct choices."}
        labels = [self._card_text(option, 48) for option in options]
        if self.other_choice:
            labels = [
                label for label in labels if normalized(label).rstrip(" .…") != self.other_choice
            ]
        unique_labels = {unicodedata.normalize("NFKC", value).casefold() for value in labels}
        if (
            not 2 <= len(labels) <= 4
            or len(unique_labels) != len(labels)
            or any(not value or len(value.splitlines()) != 1 for value in labels)
        ):
            return {"error": "Use 2 to 4 distinct short choices. Ask open-ended questions in chat."}
        pending = self.broker.request(
            {
                "questions": [
                    {"id": "choice", "question": question, "kind": "single", "options": labels}
                ]
            }
        )
        if pending.get("status") != "pending":
            return pending
        identifier = pending["request_id"]
        onboarding = args.get("onboarding") is True
        greeting = ""
        if onboarding:
            first_run = self.first_run
            greeting = self._card_text(args.get("greeting"), 160)
            if first_run is None or not (
                number := first_run.question(
                    has_greeting=bool(
                        greeting
                        and normalized(first_run.name) in normalized(greeting)
                        and len(greeting.splitlines()) == 1
                        and normalized(question) not in normalized(greeting)
                    )
                )
            ):
                self.broker.reset()
                return {
                    "error": "Onboarding is unavailable or finished. Offer something concrete, or start the user's task."
                }
            if number != 1:
                greeting = ""
        publish(
            {
                "questionId": identifier,
                "text": question,
                "options": [
                    {
                        "id": str(index + 1),
                        "label": label,
                        "style": "primary" if index == 0 else "neutral",
                    }
                    for index, label in enumerate(labels)
                ],
                "allowOther": True,
                **({"onboarding": True, "greeting": greeting} if onboarding else {}),
                **({"description": description} if description else {}),
            }
        )
        result = self.broker.collect(identifier, cancellation_token=self)
        if result.get("status") != "answered":
            if result.get("status") == "timed_out":
                publish({"questionId": identifier, "timedOut": True})
            return {
                "status": result.get("status"),
                "guidance": "No choice was made. Do not assume one.",
            }
        answer = result["answers"][0]
        return {"status": "answered", "answer": answer["text"] or answer["selected"][0]}

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()

    def _card_text(self, value: Any, limit: int) -> str:
        clean = self._clean(value, limit)
        return self.screen_text(clean) if clean and self.screen_text is not None else clean

    @staticmethod
    def _clean(value: Any, limit: int, *, model_text: bool = True) -> str:
        if not isinstance(value, str) or len(value) > limit:
            return ""
        cleaned = _public_text(value).strip()
        if cleaned != value.strip() or (
            model_text and not screened_prose(cleaned, private_values=set(), questions=[])
        ):
            return ""
        return cleaned

    def answer(self, command: dict[str, Any]) -> str | None:
        active = self.broker.active
        if active is None or command.get("questionId") != active.id:
            return None
        if set(command) == {"type", "questionId", "optionId"}:
            options = {str(i + 1): label for i, label in enumerate(active.questions[0].options)}
            option = command["optionId"]
            if not isinstance(option, str) or option not in options:
                return None
            answer = options[option]
            submission = {"id": "choice", "selected": [answer]}
        elif set(command) == {"type", "questionId", "text"}:
            answer = self._clean(command["text"], MAX_ANSWER_CHARS, model_text=False)
            if not answer:
                return None
            submission = {"id": "choice", "text": answer}
        else:
            return None
        return answer if self.broker.submit(active.id, [submission]) else None

    def tool(self) -> ToolDef:
        string = {"type": "string"}
        return ToolDef(
            QUESTION_TOOL,
            "Pause for one consequential decision with 2 to 4 short distinct options in the user's "
            "language. Put the expected choice first. Do not include an Other option. Check supplied "
            "memory and the shared profile first. Ask for the missing time before scheduling work "
            "when the person supplied only a day. Ask open-ended questions in plain chat. "
            "Use this by itself. The answer is the person's decision on this question, not their "
            "approval of a step: a tool step that needs approval shows its own card, so call that "
            "tool instead of asking about the step here. While "
            "first-run instructions are active, mark setup questions as onboarding and put your "
            "first short greeting with the owl's name in greeting. Keep the question out of that "
            "greeting. A real request takes priority over setup.",
            {
                "type": "object",
                "properties": {
                    "question": string,
                    "description": string,
                    "onboarding": {"type": "boolean"},
                    "greeting": string,
                    "options": {"type": "array", "items": string, "minItems": 2, "maxItems": 4},
                },
                "required": ["question", "options"],
                "additionalProperties": False,
            },
            self.ask,
            {"eager_schema": True, "read_only_context": True},
        )
