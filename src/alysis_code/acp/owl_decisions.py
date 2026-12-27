"""A negotiated Owls decision keeps the engine job suspended until the person answers."""

from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from ..agent.owl_team import owl_target
from ..agent.tool_definition import ToolDef
from ..bots.owl_language import normalized
from ..bots.reply_style import REPLY_LANGUAGE, without_routing
from ..ide.approval_binding import approval_file_names
from ..ide.protocol import redact_secrets
from ..owls_failures import display_name
from ..person_request import schedule_target_matches
from ..private_text import holds_private_text
from ..user_questions import MAX_ANSWER_CHARS, UserQuestionBroker
from .owl_first_run import OwlFirstRun
from .owl_text import screened_prose
from .owl_turn import _PRIVATE_ENVELOPE, _public_text

QUESTION_TOOL = "ask_owl_question"
DECISION_TIMEOUT = 30 * 60
# How much a card shows of each part. The tool's schema and its error name them, so an owl that wrote more shortens it.
CARD_CHARS = {"question": 400, "description": 1_200, "options": 120, "greeting": 160}
DECISION_GUIDANCE = (
    "Use the decision-card tool for consequential choices with two to four clear options that are "
    "the person's to make. A choice they left to you is yours: make it. A tool step that needs "
    "their approval shows them its own card with exactly what it will do, and they agree or say no "
    "there. So call the tool with what you chose, and never ask about that step first, on a "
    "decision card or in prose, unless it gives someone a code, money or access. "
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
# Told only the answer, an owl often took it for the end of its work, or asked for the same yes again.
ANSWERED_QUESTION = (
    "That is their decision. Do now what it settles, in this same turn, and don't ask for it again."
)
# The person is away. They read the reply when they are back and answer it in the chat.
UNANSWERED_QUESTION = (
    "Nobody answered in time, so no choice was made: do not assume one. The person is away, so "
    "another card now would wait for nobody too. Go on with what doesn't depend on their answer, "
    "then leave the question in your reply, with what they need to know to answer it. They can "
    "answer in the chat at any time."
)
FIRST_RUN_CARD_GUIDANCE = (
    "When setup is active and the person only greets you or invites you to get started, use "
    "ask_owl_question before writing any chat reply. Set onboarding to true. Put the short "
    "greeting with your name in greeting, and ask one useful starter question with choices "
    + REPLY_LANGUAGE
    + ". The card provides the open choice. A starter preference does not "
    "need to be consequential. If the person already asks you to do or answer something, "
    "skip setup and deal with their request."
)


# The fixed words of an approval card, each under the key a host can show it by in the person's
# language (turn contract ApprovalCopyKey). Titles are written without their question mark: the
# English card adds "?", and a host adds its language's own. A pair is the words for one and for
# any other count. Values that come from the tool, the person or the owl (file names, commands,
# app and owl names, a routine's name) are never translated: they go along as parameters.
CARD_WORDS: dict[str, str | tuple[str, str]] = {
    "title.replaceFile": "Replace the file",
    "title.replaceNamed": "Replace {name}",
    "title.operation": "{operation}",
    "title.operationScope": "{operation} ({scope})",
    "title.operationIn": "{operation} in {app}",
    "title.runCommand": "Run this command on your computer",
    "title.runCommandScope": "Run this command on your computer ({scope})",
    "title.runCommandIn": "Run this command on your computer in {app}",
    "title.allowChange": "Allow this change",
    "title.allowChangeScope": "Allow this change ({scope})",
    "title.allowChangeIn": "Allow this change in {app}",
    "title.forgetMemories": "Forget matching memories",
    "title.removeNote": "Remove this saved note",
    "title.createOwl": "Create a new owl",
    "title.shareTaskWith": "Share this task with {names}",
    "title.shareTaskWithOwls": (
        "Share this task with {count} owl",
        "Share this task with {count} owls",
    ),
    "title.shareTaskWithOwl": "Share this task with another owl",
    "action.replaceFile": "replace the file",
    "action.runCommand": "run the command",
    "action.takeAction": "take that action",
    "action.forgetMemories": "forget matching memories",
    "action.removeNote": "remove this saved note",
    "action.createRoutine": "create this routine",
    "action.createOwl": "create this owl",
    "action.shareTask": "share this task",
    "label.app": "App",
    "label.action": "Action",
    "label.scope": "Scope",
    "label.matching": "Matching",
    "label.note": "Note",
    "label.where": "Where",
    "label.when": "When",
    "label.firstRun": "First run",
    "label.owl": "Owl",
    "label.runsOn": "Runs on",
    "label.settings": "Settings",
    "label.task": "Task",
    "label.name": "Name",
    "label.role": "Role",
    "label.instructions": "Instructions",
    "label.completeWhen": "Complete when",
    "value.selectedItems": ("{count} selected item", "{count} selected items"),
    "value.selectedItemsScope": (
        "{count} selected item · {scope}",
        "{count} selected items · {scope}",
    ),
    "value.whereConversation": "Only this conversation’s notes",
    "value.whereOwlAndProfile": "This owl’s notes and your shared profile",
    "value.whereEverything": (
        "This conversation’s notes, this owl’s saved notes and your shared profile"
    ),
    "value.whereOwlNotes": "This owl’s saved notes",
    "value.whereConversationOrOwl": "This conversation’s notes or this owl’s saved notes",
    "value.privateText": "Private text",
    "value.alsoAtStartup": "{when} · Also at startup",
}


def card_words(key: str, **params: str | int) -> str:
    """A card's English words for a key."""
    words = CARD_WORDS[key]
    if isinstance(words, tuple):
        words = words[0] if params.get("count") == 1 else words[1]
    return words.format(**params)


def _ref(key: str, **params: str | int) -> dict[str, Any] | None:
    """The key a host translates; none when a parameter can't travel as one line of text."""
    for value in params.values():
        if isinstance(value, str) and (not value.strip() or len(value.splitlines()) != 1):
            return None
        if isinstance(value, int) and (isinstance(value, bool) or value < 0):
            return None
    return {"key": key, **({"params": dict(params)} if params else {})}


def _detail(label: str, value: str, value_copy: dict[str, Any] | None = None) -> dict[str, Any]:
    copy: dict[str, Any] = {"label": _ref(label)}
    if value_copy:
        copy["value"] = value_copy
    return {"label": card_words(label), "value": value, "copy": copy}


def _card_copy(title: dict[str, Any] | None, action: str) -> dict[str, Any]:
    return {"copy": {**({"title": title} if title else {}), "action": _ref(action)}}


def _without_copy(card: dict[str, Any]) -> dict[str, Any]:
    """The card as a host that asked for no copy gets it: it refuses fields it doesn't know."""

    def bare(item: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in item.items() if key != "copy"}

    return {**bare(card), "details": [bare(detail) for detail in card["details"]]}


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
    payload: dict[str, Any],
    call: dict[str, Any],
    *,
    owl_names: dict[str, str] | None = None,
    workspace: Path | None = None,
    copy: bool = False,
) -> dict[str, Any]:
    """The card for one approval, in English. With `copy` (the host asked for it this turn), its
    fixed words also carry the keys the host shows them by in the person's language."""
    card = _approval_card(payload, call, owl_names or {}, workspace)
    return card if copy else _without_copy(card)


def _approval_card(
    payload: dict[str, Any],
    call: dict[str, Any],
    owl_names: dict[str, str],
    workspace: Path | None,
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
    files = _files(payload, workspace)
    named = {os.path.normpath(file) for file in (*_files(payload), *files)}
    scope = [
        _with_hidden_signs(_public_text(str(value))).strip()
        for key, value in arguments.items()
        if key in {"account", "target", "path", "label", "count", "limit", "name", "query"}
        and type(value) in {str, int}
        # The approval names its files itself, below.
        and not (key == "path" and os.path.normpath(str(value)) in named)
    ]
    scope = [value for value in scope if value and len(value.splitlines()) == 1]
    shown = [_shown_file(file) for file in files[:4]]
    # Each thing is named once. Complete names are compared, never shortened or case-folded ones.
    # A long path or name keeps its end, which says what kind of file it is.
    scope = [
        f"…{value[-179:]}" if len(value) > 180 and value in shown else value[:180]
        for value in dict.fromkeys([*scope, *shown])
        if value
    ]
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
            if card := _routine_card(arguments, owl_names):
                return card
        if host_tool == "memory_update" and arguments.get("action") in ("forget", "remove"):
            return _memory_removal(arguments)
        if not destructive and host_tool in ("create_bot", "coordinate_bots"):
            return _owl_approval(host_tool, arguments, owl_names)
        if not destructive:
            if card := _picture_card(host_tool, arguments, risk):
                return card
    if not unverified and metadata.get("mcp_server_id") == "email":
        if card := _email_card(metadata.get("host_mcp_tool"), arguments):
            return card
    if not (app or operation or metadata.get("mcp_server_id")):
        if card := _file_card(payload, arguments, files, destructive=destructive, risk=risk):
            return card
    computer = call.get("kind") == "execute"
    title_copy: dict[str, Any] | None = None
    scope_copy: dict[str, Any] | None = None
    if metadata.get("owl_file_replace") is True:
        preview = _with_hidden_signs(_public_text(str(payload.get("preview") or ""))).rstrip(" ?")
        title = (preview or card_words("title.replaceFile")) + "?"
        action = "action.replaceFile"
        name = (
            _with_hidden_signs(_public_text(files[0])).strip()
            if isinstance(files, list) and len(files) == 1 and isinstance(files[0], str)
            else ""
        )
        if not preview:
            title_copy = _ref("title.replaceFile")
        elif name and preview == card_words("title.replaceNamed", name=name):
            title_copy = _ref("title.replaceNamed", name=name)
    else:
        # A destructive mark says the action can't be undone (sending, publishing, moving money,
        # deleting), never which of these it is: the card names the tool's own title and the
        # warning, and claims no deletion the tool didn't declare.
        action = "action.runCommand" if computer else "action.takeAction"
        named = operation.rstrip(" .?") if operation and len(operation.splitlines()) == 1 else ""
        base = (
            "operation"
            if named
            else "runCommand"
            if computer and not destructive
            else "allowChange"
        )
        chosen = ""
        if destructive and selected_count:
            chosen = card_words("value.selectedItems", count=selected_count)
            scope_copy = (
                _ref("value.selectedItemsScope", count=selected_count, scope=" · ".join(scope))
                if scope
                else _ref("value.selectedItems", count=selected_count)
            )

        def asked(scope: list[str]) -> tuple[str, dict[str, str]]:
            words = {"operation": named} if named else {}
            if scope:
                return f"title.{base}Scope", {**words, "scope": ", ".join(scope)}
            if app:
                return f"title.{base}In", {**words, "app": app}
            return f"title.{base}", words

        # The count is in words of ours, so it is no parameter: the scope below has it by key.
        key, words = asked(scope)
        title_copy = _ref(key, **words)
        if chosen:
            scope.insert(0, chosen)
            key, words = asked(scope)
        title = card_words(key, **words) + "?"
        if destructive and not named:
            # No key says this. In another language the title asks about the change, and the
            # card's warning says that it can't be undone.
            allow = card_words("title.allowChange")
            title = "Allow an action that can't be undone" + title.removeprefix(allow)
    return {
        "title": title,
        "action": card_words(action),
        "details": [
            _detail(label, value, value_copy)
            for label, value, value_copy in (
                ("label.app", app, None),
                ("label.action", operation or title.rstrip("?"), None if operation else title_copy),
                ("label.scope", " · ".join(scope), scope_copy),
            )
            if value
        ],
        **_card_copy(title_copy, action),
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


def _files(payload: dict[str, Any], workspace: Path | None = None) -> list[str]:
    """The files an approval is about, each once, as the Engine bound them to it.

    With the owl's folder, a file in it goes by its name there.
    """
    files = payload.get("files")
    if not isinstance(files, list):
        return []
    named = [file for file in files if isinstance(file, str) and file.strip()]
    if workspace is not None:
        named = approval_file_names(named, project_root=workspace)
    return list(dict.fromkeys(named))


def _shown_file(file: str) -> str:
    """A file an approval names, on one line.

    Where the file is belongs to what the person decides about, so the check that keeps local paths
    out of other labels sees each part of the path by itself. A sign that would turn the name around
    shows as one, or "invoice<it>fdp.exe" would read as "invoiceexe.pdf".
    """
    parts = re.split(r"([\\/])", redact_secrets(file))
    shown = "".join(_public_text(part) or "…" if part else "" for part in parts)
    return _with_hidden_signs(" ".join(shown.split("\n"))).strip()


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
    payload: dict[str, Any],
    arguments: dict[str, Any],
    files: list[str],
    *,
    destructive: bool,
    risk: Any,
) -> dict[str, Any] | None:
    """One of the Engine's own file steps: what it does, and the files the approval is bound to.

    The tool's input can spell the same file another way (another base folder, a leading dot), so
    the names come from the approval alone.
    """
    kind, metadata = payload.get("approval_kind"), payload.get("metadata") or {}
    steps = _FILE_STEPS.get(kind) if isinstance(kind, str) else None
    # One line each, and a name that can't be shown still counts.
    names = [_shown_file(file) or "…" for file in files]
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


#: The host's picture tools, which draw with the person's own image key: title, what they allow, and
#: the step's own id, which a client translates.
_PICTURE_STEPS = {
    "generate_image": ("Make this picture?", "make this picture", "pictureMake"),
    "edit_image": ("Change this picture?", "change this picture", "pictureChange"),
}


def _picture_card(tool: Any, arguments: dict[str, Any], risk: Any) -> dict[str, Any] | None:
    """What the picture is to show, and the pictures and file it is about."""
    step = _PICTURE_STEPS.get(tool) if isinstance(tool, str) else None
    if step is None:
        return None
    fields = (
        ("Picture", arguments.get("image")),
        ("Description", arguments.get("prompt")),
        # Each of these pictures goes to the service that draws, the one with the person's marks too.
        ("Works from", _listed([_listed(arguments.get("references")), arguments.get("markup")])),
        ("File", arguments.get("save_as")),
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
        **_severity(False, risk),
        "raw": {
            "operationId": operation,
            "request": redact_secrets(json.dumps(arguments, ensure_ascii=False, indent=2))[:8000],
        },
    }


#: Characters nobody sees that can make a line read as another one: the ones that turn its direction.
_TURNS_TEXT = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _with_hidden_signs(value: str) -> str:
    """``value`` with every character that would hide something shown as one."""
    return "".join(
        "\ufffd"
        if char in _TURNS_TEXT or (unicodedata.category(char) == "Cc" and char not in "\n\r\t")
        else char
        for char in value
    )


def _as_sent(value: str) -> str:
    """An outgoing message's own words, whatever they look like: the person answers for them, so a field that is sent is never
    left off the card. Only a secret is replaced, and a character that would hide something shows as one."""
    shown = _with_hidden_signs(redact_secrets(value)).strip()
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
        where = "value.whereConversation"
    elif forget:
        where = "value.whereOwlAndProfile" if scope == "everywhere" else "value.whereEverything"
    else:
        where = "value.whereOwlNotes" if scope == "everywhere" else "value.whereConversationOrOwl"
    passage = arguments.get("old_text")
    match = _public_text(passage).strip() if isinstance(passage, str) else ""
    title = "title.forgetMemories" if forget else "title.removeNote"
    action = "action.forgetMemories" if forget else "action.removeNote"
    return {
        "title": card_words(title) + "?",
        "action": card_words(action),
        "details": [
            _detail(
                "label.matching" if forget else "label.note",
                match or card_words("value.privateText"),
                None if match else _ref("value.privateText"),
            ),
            _detail("label.where", card_words(where), _ref(where)),
        ],
        **_card_copy(_ref(title), action),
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
    when_copy = None
    if preview.get("runOnStartup") is True:
        when_copy = _ref("value.alsoAtStartup", when=when)
        when = card_words("value.alsoAtStartup", when=when)
    fields = [
        ("label.when", when, when_copy),
        ("label.firstRun", field("nextRun"), None),
        ("label.owl", owl, None),
        ("label.runsOn", "Cloud" if preview.get("cloud") is True else "", None),
        ("label.settings", settings, None),
        ("label.task", instructions, None),
    ]
    return {
        "title": name,
        "action": card_words("action.createRoutine"),
        "raw": {"operationId": "scheduleCreate"},
        "details": [_detail(label, value, copy) for label, value, copy in fields if value],
        **_card_copy(None, "action.createRoutine"),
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
    words: dict[str, str | int] = {}
    if tool == "create_bot":
        title, action = "title.createOwl", "action.createOwl"
        fields = (
            ("label.name", "name"),
            ("label.role", "role"),
            ("label.instructions", "instructions"),
        )
    else:
        targets = arguments.get("bot_ids")
        names = [
            owl_names.get(owl_target(item, owl_names) or "")
            for item in (targets if isinstance(targets, list) else [])
        ]
        if names and all(names):
            title, words = "title.shareTaskWith", {"names": ", ".join(names)}
        elif len(names) > 1:
            title, words = "title.shareTaskWithOwls", {"count": len(names)}
        else:
            title = "title.shareTaskWithOwl"
        action = "action.shareTask"
        fields = (("label.task", "message"), ("label.completeWhen", "done_when"))
    return {
        "title": card_words(title, **words) + "?",
        "action": card_words(action),
        "details": [
            _detail(label, value)
            for label, key in fields
            if isinstance(raw := arguments.get(key), str) and (value := _public_text(raw).strip())
        ],
        **_card_copy(_ref(title, **words), action),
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
        options = args.get("options")
        choices = options if isinstance(options, list) else []
        parts = [(key, args.get(key)) for key in ("question", "description")]
        parts += [("options", choice) for choice in choices]
        for key, value in parts:
            if isinstance(value, str) and len(value.strip()) > CARD_CHARS[key]:
                part = "one of the options" if key == "options" else f"the {key}"
                return {
                    "error": f"No card was shown yet: {part} has {len(value.strip())} characters "
                    f"and a card shows {CARD_CHARS[key]}. Shorten it and ask again.",
                    "dispatched": False,
                }
        question = self._card_line(args.get("question"), "question")
        description = self._card_text(args.get("description"), "description")
        if not question:
            return {
                "error": "Write one short question with 2 to 4 distinct choices.",
                "dispatched": False,
            }
        labels = [self._card_line(choice, "options") for choice in choices]
        if self.other_choice:
            labels = [
                label for label in labels if normalized(label).rstrip(" .…") != self.other_choice
            ]
        unique_labels = {unicodedata.normalize("NFKC", value).casefold() for value in labels}
        if not 2 <= len(labels) <= 4 or len(unique_labels) != len(labels) or not all(labels):
            return {
                "error": "Use 2 to 4 distinct short choices. Ask open-ended questions in chat.",
                "dispatched": False,
            }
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
            greeting = self._card_text(args.get("greeting"), "greeting")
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
                return {"status": "timed_out", "guidance": UNANSWERED_QUESTION}
            return {
                "status": result.get("status"),
                "guidance": "No choice was made. Do not assume one.",
            }
        answer = result["answers"][0]
        return {
            "status": "answered",
            "answer": answer["text"] or answer["selected"][0],
            "guidance": ANSWERED_QUESTION,
        }

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()

    def _card_text(self, value: Any, part: str) -> str:
        clean = self._clean(value, CARD_CHARS[part])
        return self.screen_text(clean) if clean and self.screen_text is not None else clean

    def _card_line(self, value: Any, part: str) -> str:
        return self._card_text(" ".join(value.split()) if isinstance(value, str) else value, part)

    @staticmethod
    def _clean(value: Any, limit: int) -> str:
        if not isinstance(value, str) or len(value) > limit:
            return ""
        cleaned = _public_text(value).strip()
        if cleaned != value.strip() or not screened_prose(
            cleaned, private_values=set(), questions=[]
        ):
            return ""
        return cleaned

    @staticmethod
    def _typed(value: Any) -> str:
        """The person's own words, whatever they name: a folder, a tool, a link, a piece of JSON.
        Only what may never enter the conversation is refused: a secret, by the rule for every
        message a person types, or the host's own markers."""
        if not isinstance(value, str) or len(value) > MAX_ANSWER_CHARS:
            return ""
        if (
            holds_private_text(value)
            or without_routing(value) != value
            or _PRIVATE_ENVELOPE.search(value)
        ):
            return ""
        return value.strip()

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
            answer = self._typed(command["text"])
            if not answer:
                return None
            submission = {"id": "choice", "text": answer}
        else:
            return None
        return answer if self.broker.submit(active.id, [submission]) else None

    def tool(self) -> ToolDef:
        text = {part: {"type": "string", "maxLength": limit} for part, limit in CARD_CHARS.items()}
        return ToolDef(
            QUESTION_TOOL,
            "Pause for one consequential decision with 2 to 4 short distinct options "
            + REPLY_LANGUAGE
            + ". Put the expected choice first. Do not include an Other option. Check supplied "
            "memory and the shared profile first. Ask for the missing time before scheduling work "
            "when the person supplied only a day. Ask open-ended questions in plain chat. "
            "Use this by itself. The answer is the person's decision on this question. A tool "
            "step that needs approval shows its own card, so call that tool instead of asking "
            "about the step here: a yes here doesn't stand in for it. For a step that shows no "
            "card of its own, as on a website, a yes here is their go-ahead. While "
            "first-run instructions are active, mark setup questions as onboarding and put your "
            "first short greeting with the owl's name in greeting. Keep the question out of that "
            "greeting. A real request takes priority over setup.",
            {
                "type": "object",
                "properties": {
                    "question": text["question"],
                    "description": text["description"],
                    "onboarding": {"type": "boolean"},
                    "greeting": text["greeting"],
                    "options": {
                        "type": "array",
                        "items": text["options"],
                        "minItems": 2,
                        "maxItems": 4,
                    },
                },
                "required": ["question", "options"],
                "additionalProperties": False,
            },
            self.ask,
            {"eager_schema": True, "read_only_context": True},
        )
