"""A negotiated Owls decision keeps the engine job suspended until the person answers."""

from __future__ import annotations

import json
import threading
import unicodedata
from collections.abc import Callable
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
    "Use the decision-card tool for consequential choices with two to four clear options. "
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


def approval_card(
    payload: dict[str, Any], call: dict[str, Any], *, owl_names: dict[str, str] | None = None
) -> dict[str, Any]:
    metadata = payload.get("metadata") or {}
    unverified = metadata.get("unverified_connector") is True
    # A previous tool event may describe different inputs. An opaque action
    # must display the exact arguments bound to this specific approval.
    arguments = None if unverified else call.get("rawInput")
    if not isinstance(arguments, dict):
        preview = str(payload.get("preview") or "")
        source = preview.rpartition("\nargs:\n")[2]
        if preview.startswith(
            (
                "mcp__agents__create_bot\n",
                "mcp__agents__coordinate_bots\n",
                "mcp__agents__memory_update\n",
            )
        ):
            source = preview.partition("\n")[2]
        if source:
            try:
                arguments = json.loads(source)
            except ValueError:
                arguments = None
    arguments = redact_secrets(arguments) if isinstance(arguments, dict) else {}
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
    scope = [
        _public_text(str(value)).strip()
        for key, value in arguments.items()
        if key in {"account", "target", "path", "label", "count", "limit", "name", "query"}
        and type(value) in {str, int}
    ]
    scope = [value[:180] for value in scope if value and len(value.splitlines()) == 1]
    files = payload.get("files")
    if isinstance(files, list):
        scope.extend(
            _public_text(value).strip()[:180]
            for value in files[:4]
            if isinstance(value, str) and value.strip()
        )
    destructive = (
        risk == "destructive"
        or payload.get("destructive") is True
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
        if host_tool == "memory_update" and arguments.get("action") in ("forget", "remove"):
            return _memory_removal(arguments)
        if not destructive and host_tool in ("create_bot", "coordinate_bots"):
            return _owl_approval(host_tool, arguments, owl_names or {})
    # For one local edit the tool and the approval can name the very same path.
    # Compare complete inputs, never shortened labels or case-folded filenames.
    path = arguments.get("path")
    if (
        payload.get("approval_kind") in ("fs_write", "fs_edit")
        and call.get("kind") != "execute"
        and not (destructive or app or operation or risk or metadata.get("mcp_server_id"))
        and isinstance(path, str)
        and path
        and files == [path]
        and scope == [path, path]
    ):
        return {
            "title": "Allow this file change?",
            "action": "change this file",
            "details": [{"label": "Scope", "value": path}],
            "intent": "warning",
            "raw": {"request": json.dumps(arguments, ensure_ascii=False, indent=2)[:8000]},
        }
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
    warning = (
        "irreversible"
        if destructive
        else "security"
        if risk == "security"
        else "sharesData"
        if risk == "public"
        else ""
    )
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
        "intent": "destructive" if destructive else "primary" if risk == "public" else "warning",
        **({"warning": warning} if warning else {}),
        **(
            {"raw": {"request": json.dumps(arguments, ensure_ascii=False, indent=2)[:8000]}}
            if arguments
            else {}
        ),
    }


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
            "Use this by itself. The answer is the person's decision on this question; a step "
            "that needs an approval card still gets one. While "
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
