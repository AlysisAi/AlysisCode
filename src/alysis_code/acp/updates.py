"""ACP ``session/update`` notifications for one session, from the engine's IDE bridge events.

What is sent:

- the assistant's text (top-level only; a subagent reports back through its tool result) as
  ``agent_message_chunk``;
- the provider's reasoning display text as ``agent_thought_chunk``;
- each tool call as ``tool_call``, then ``tool_call_update`` when it ends;
- the plan, whenever the model changes it, as ACP's ``plan`` update (``plan_update.py``).

ACP v1 cannot take back text already sent. When a provider restarts a streamed answer, the
retried text is held: if it repeats what was sent and goes on, only the new part is sent; if it
says something else, the whole new answer follows after a blank line once it is complete, so
the reply the person reads always ends with the full, final answer.

The engine may also answer again in a later message of the same prompt, after a check asks the
model to look once more. A message is held while it repeats one already sent in this prompt
(whitespace aside): if it ends the same, nothing more is sent; once it says something else, it
is sent from its start.

In a session whose answers are checked (``session/new`` with ``_meta.alysis.replyCheck``), no
answer is sent before the check passes it. The text of each message is held: it is sent when a
tool call follows it (it was the model's words before acting), when the engine's check passes it,
or when the turn ends on it (a message no check ran on, such as the engine's own). A draft the
check sends back is never sent, nor is one the turn goes on past. While the check runs, the host
sees it as a tool call of its own.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..agent.plan_state import PLAN_UPDATED_EVENT
from ..ide.activity_events import tool_activity
from ..surface.events import started_arguments
from .plan_update import acp_plan_update

# Engine activity kinds as ACP tool kinds (read, edit, delete, move, search, execute, think,
# fetch, switch_mode, other).
_TOOL_KINDS = {
    "read": "read",
    "search": "search",
    "edit": "edit",
    "command": "execute",
    "test": "execute",
    "service": "execute",
    "network": "fetch",
    "plan": "think",
}
_OPERATION_KINDS = {"delete_file": "delete", "move_file": "move"}
_PATH_KINDS = frozenset({"read", "edit", "delete", "move"})
MAX_TOOL_TEXT_CHARS = 4000
REPLY_CHECK_EVENT = "reply_check"
REPLY_CHECK_TITLE = "Checking the answer against what was done"
_INTERNAL_TRACE = {"alysis": {"traceVisibility": "internal"}}
_INTERNAL_TOOLS = frozenset(
    {
        "reply_check",
        "update_plan",
        "write_plan",
        "todo_write",
        "todowrite",
        "think",
        "list_memories",
        "read_memory",
        "memory_history",
        "memory_source_read",
        "search_history",
        "read_message",
        "read_working_note",
        "search_working_notes",
        "save_working_note",
        "consolidate_working_notes",
        "tool_search",
        "tool_details",
        "list_peer_bots",
        "task_artifacts",
        "send_owl_message",
        "suggest_next_steps",
        "check_account_connection",
        "select_working_folder",
    }
)


def internal_owl_tool(payload: Mapping[str, Any]) -> bool:
    name = payload.get("name")
    return payload.get("visibility") == "internal" or (
        isinstance(name, str) and (name in _INTERNAL_TOOLS or name.startswith("internal_"))
    )


def shown_owl_step(name: str) -> bool:
    """Whether a call shows in an owl's turn as a step of its own (acp/owl_turn.py start_step):
    not its internal tools (its notes, its tool search, its chat messages) and not a plan."""
    return (
        not internal_owl_tool({"name": name})
        and tool_activity(call_id="", name=name).kind != "plan"
    )


class SessionUpdates:
    def __init__(
        self, workspace: Path, *, checked_answers: bool = False, deferred_answers: bool = False
    ) -> None:
        self._workspace = workspace
        # Answers are checked before they are final: messages are held (see the module docstring).
        self._checked_answers = checked_answers
        self._deferred_answers = deferred_answers
        self._draft = ""
        self._closed: str | None = None
        self._passed = False
        self._check_call: str | None = None
        self._checks = 0
        self._tools: dict[str, dict[str, Any]] = {}
        self._sent = ""
        self._held: str | None = None
        # The messages sent in this prompt, whitespace collapsed, and a new message held while it
        # repeats one of them.
        self._prompt_texts: list[str] = []
        self._echo: str | None = None
        # A message was shown and no tool call came after it: a host runs the next message on
        # after it, so that one starts on a new paragraph.
        self._apart = False

    def tool(self, tool_call_id: str) -> Mapping[str, Any] | None:
        """The ``tool_call`` sent for ``tool_call_id``, if any."""
        return self._tools.get(tool_call_id)

    def updates(
        self, event_type: str, payload: Mapping[str, Any], *, skip_prelude: bool = False
    ) -> list[dict[str, Any]]:
        if event_type == REPLY_CHECK_EVENT:
            return self._reply_check(payload) if self._checked_answers else []
        if event_type == PLAN_UPDATED_EVENT:
            plan = acp_plan_update(payload)
            return [plan] if plan is not None else []
        if self._checked_answers or self._deferred_answers:
            held = self._held_update(event_type, payload, skip_prelude=skip_prelude)
            if held is not None:
                return held
        if event_type == "message_delta":
            return self._message_delta(payload)
        if event_type == "message_end":
            return self._message_end(payload)
        if event_type == "reasoning_delta":
            text = payload.get("text")
            return [_chunk("agent_thought_chunk", text)] if isinstance(text, str) and text else []
        if event_type == "tool_call_started":
            return self._tool_started(payload)
        if event_type == "tool_call_completed":
            return self._tool_completed(payload)
        return []

    def stopped_text(self) -> str:
        """Snapshot only the current stream, never withdrawn or reset drafts."""
        return self._draft or self._closed or self._sent

    def finish(self) -> list[dict[str, Any]]:
        """What the turn still owes when it ends without a closing message. The next prompt
        starts with nothing sent."""
        owed: list[dict[str, Any]] = []
        if self._check_call is not None:
            owed.append(self._check_update("failed"))
        if self._closed is not None:
            # The turn ended on a message no check ran on (the engine's own words, or a summary
            # it wrote when the turn ran out): it is the turn's last word.
            owed += self._close_message(self._closed)
        # A draft still being written or checked when the turn ended is never sent.
        self._draft, self._closed, self._passed = "", None, False
        owed += self._close_message("")
        self._prompt_texts = []
        self._apart = False
        return owed

    # Checked answers --------------------------------------------------------------------------

    def _held_update(
        self, event_type: str, payload: Mapping[str, Any], *, skip_prelude: bool
    ) -> list[dict[str, Any]] | None:
        """Hold drafts until the check passes or the turn closes."""
        if event_type in {"message_delta", "message_end"} and payload.get("worker_id") is not None:
            return []
        if event_type == "message_delta":
            if payload.get("reset") is True:
                # The engine took the text back (a provider restart, or a draft sent back).
                self._draft, self._closed, self._passed = "", None, False
                return []
            text = payload.get("text")
            if isinstance(text, str) and text:
                # A new message: the turn went on past a closed one no check passed.
                self._closed = None
                self._draft += text
            return []
        if event_type == "message_end":
            text = payload.get("text")
            text = text if isinstance(text, str) and text else self._draft
            self._draft = ""
            if self._passed:
                self._closed, self._passed = None, False
                return self._close_message(text)
            self._closed = text or None
            return []
        if event_type == "tool_call_started":
            # The held message was the model's words before acting: shown before the tool call.
            words = self._closed if self._closed is not None else self._draft
            self._draft, self._closed = "", None
            owed = self._close_message(words) if words and not skip_prelude else []
            return owed + self._tool_started(payload)
        if event_type == "reasoning_delta":
            self._closed = None
        return None

    def _reply_check(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        state = payload.get("state")
        if state == "started":
            owed = [self._check_update("completed")] if self._check_call is not None else []
            self._checks += 1
            self._check_call = f"reply-check-{self._checks}"
            self._apart = False
            return [
                *owed,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": self._check_call,
                    "title": REPLY_CHECK_TITLE,
                    "kind": "think",
                    "status": "in_progress",
                    "_meta": _INTERNAL_TRACE,
                },
            ]
        if state != "finished":
            return []
        outcome = payload.get("outcome")
        if outcome == "final":
            self._passed = True
        else:
            # Sent back to the model, or no verdict: the draft is never shown.
            self._draft, self._closed, self._passed = "", None, False
        if self._check_call is None:
            return []
        return [self._check_update("failed" if outcome == "unavailable" else "completed")]

    def _check_update(self, status: str) -> dict[str, Any]:
        update = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": self._check_call,
            "status": status,
            "_meta": _INTERNAL_TRACE,
        }
        self._check_call = None
        return update

    def _message_delta(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        if payload.get("worker_id") is not None:
            return []
        if payload.get("reset") is True:
            if self._echo is not None:
                self._echo = ""
            elif self._sent and self._held is None:
                self._held = ""
            return []
        text = payload.get("text")
        if not isinstance(text, str) or not text:
            return []
        if self._held is None:
            if self._echo is not None or (not self._sent and self._prompt_texts):
                return self._echo_delta(text)
            opening = not self._sent
            self._sent += text
            return [_chunk("agent_message_chunk", self._opening(text) if opening else text)]
        self._held += text
        if self._held.startswith(self._sent):
            # The retried answer repeats what was sent and goes on: send only the new part.
            fresh = self._held[len(self._sent) :]
            self._sent = self._held
            self._held = None
            return [_chunk("agent_message_chunk", fresh)] if fresh else []
        return []

    def _message_end(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        if payload.get("worker_id") is not None:
            return []
        text = payload.get("text")
        return self._close_message(text if isinstance(text, str) else "")

    def _echo_delta(self, text: str) -> list[dict[str, Any]]:
        echo = (self._echo or "") + text
        if any(previous.startswith(_collapsed(echo)) for previous in self._prompt_texts):
            self._echo = echo
            return []
        # It says something new: send it from its start and stream on.
        self._echo = None
        self._sent += echo
        return [_chunk("agent_message_chunk", self._opening(echo))]

    def _close_message(self, final: str) -> list[dict[str, Any]]:
        sent, held, echo = self._sent, self._held, self._echo
        self._sent, self._held, self._echo = "", None, None
        final = final or (held if held is not None else echo if echo is not None else sent)
        if not final:
            return []
        if self._deferred_answers:
            return [_chunk("agent_message_chunk", final)]
        if not sent and _collapsed(final) in self._prompt_texts:
            # The same answer again, from a later step of this prompt: it was already sent.
            return []
        self._prompt_texts.append(_collapsed(final))
        if final.startswith(sent):
            rest = final[len(sent) :]
            if sent:
                self._apart = True
                return [_chunk("agent_message_chunk", rest)] if rest else []
            if not rest:
                return []
            rest = self._opening(rest)
            self._apart = True
            return [_chunk("agent_message_chunk", rest)]
        # The answer changed after a restarted stream; what was sent can't be withdrawn.
        self._apart = True
        return [_chunk("agent_message_chunk", "\n\n" + final)]

    def _opening(self, text: str) -> str:
        """The first text of a message: on a new paragraph when a message shown before it had no
        tool call after it. The flag is the closing message's to set again."""
        if self._apart and not text.startswith("\n"):
            text = "\n\n" + text
        self._apart = False
        return text

    def _tool_started(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        call_id = payload.get("call_id")
        name = payload.get("name")
        if not isinstance(call_id, str) or not call_id or not isinstance(name, str):
            return []
        # The engine's events name an MCP tool only as an external tool; its full name comes beside.
        mcp_tool = payload.get("mcp_tool")
        if isinstance(mcp_tool, str) and mcp_tool.startswith("mcp__"):
            name = mcp_tool
        arguments = _arguments(payload.get("arguments_preview"))
        activity = tool_activity(call_id=call_id, name=name, arguments=started_arguments(payload))
        kind = _OPERATION_KINDS.get(activity.operation) or _TOOL_KINDS.get(activity.kind, "other")
        update: dict[str, Any] = {
            "sessionUpdate": "tool_call",
            "toolCallId": call_id,
            # An MCP tool keeps its full name (mcp__<server>__<tool>): hosts key saved grants on it.
            "title": name if name.startswith("mcp__") else _title(activity),
            "kind": kind,
            "status": "in_progress",
        }
        if arguments is not None:
            update["rawInput"] = arguments
        if internal_owl_tool(payload) or kind == "think":
            update["_meta"] = _INTERNAL_TRACE
        location = self._location(activity.target) if kind in _PATH_KINDS else None
        if location is not None:
            update["locations"] = [{"path": location}]
        self._tools[call_id] = update
        self._apart = False
        return [update]

    def _tool_completed(self, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
        call_id = payload.get("call_id")
        if not isinstance(call_id, str) or call_id not in self._tools:
            return []
        update: dict[str, Any] = {
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "status": "completed" if payload.get("success") is True else "failed",
        }
        if self._tools[call_id].get("_meta") == _INTERNAL_TRACE:
            update["_meta"] = _INTERNAL_TRACE
        preview = payload.get("result_preview")
        if isinstance(preview, str) and preview.strip():
            update["content"] = [
                {"type": "content", "content": {"type": "text", "text": _bounded(preview)}}
            ]
        return [update]

    def _location(self, target: str | None) -> str | None:
        if not target or "://" in target:
            return None
        path = Path(target)
        return str(path if path.is_absolute() else self._workspace / path)


def permission_tool_call(
    payload: Mapping[str, Any], *, known: Mapping[str, Any] | None, workspace: Path
) -> dict[str, Any]:
    """The ``toolCall`` of a ``session/request_permission`` for an engine approval prompt."""
    approval_id = str(payload.get("approval_id") or "")
    tool_call_id = payload.get("tool_call_id")
    call: dict[str, Any] = {
        "toolCallId": tool_call_id
        if isinstance(tool_call_id, str) and tool_call_id
        else f"approval-{approval_id}"
    }
    approval_kind = str(payload.get("approval_kind") or "")
    command = payload.get("command") if isinstance(payload.get("command"), str) else ""
    if known is not None:
        call["title"] = known.get("title")
        call["kind"] = known.get("kind", "other")
        if "rawInput" in known:
            call["rawInput"] = dict(known["rawInput"])
    elif approval_kind.startswith("mcp_tool_run") and command.startswith("mcp__"):
        # An MCP approval names the tool by its full name, as its tool call does.
        call["title"] = command
        call["kind"] = "other"
    else:
        shown = str(payload.get("preview") or payload.get("prompt_text") or approval_kind)
        call["title"] = shown.strip().splitlines()[0] if shown.strip() else approval_kind
        call["kind"] = "other"
    if approval_kind.startswith(("shell_", "verify_")):
        # Only a command the shell runs is a command line; hosts check those before allowing.
        call["kind"] = "execute"
        if command:
            call.setdefault("rawInput", {})["command"] = command
    files = payload.get("files")
    if isinstance(files, list):
        locations = [
            {"path": str(Path(item) if Path(item).is_absolute() else workspace / item)}
            for item in files
            if isinstance(item, str) and item
        ]
        if locations:
            call["locations"] = locations
    reason = payload.get("reason")
    if isinstance(reason, str) and reason.strip():
        call["content"] = [{"type": "content", "content": {"type": "text", "text": reason}}]
    metadata = payload.get("metadata")
    alysis: dict[str, Any] = {}
    if isinstance(metadata, Mapping) and any(
        metadata.get(flag) is True for flag in _FRESH_DECISION_FLAGS
    ):
        # The engine wants a fresh decision for this one: a host must not answer it from a saved
        # or session-wide grant ("Always allow"), only from a person (or a grant that covers
        # everything the person chose for the whole chat).
        alysis["askEveryTime"] = True
    if isinstance(metadata, Mapping) and metadata.get("owl_file_replace") is True:
        call["kind"] = "delete"
        call["title"] = str(payload.get("preview") or "Replace file")
        call.pop("rawInput", None)
        alysis["artifactOverwrite"] = True
    declared = declared_tool(metadata)
    if declared is not None:
        alysis["tool"] = declared
    if alysis:
        call["_meta"] = {"alysis": alysis}
    return call


def declared_tool(metadata: Any) -> dict[str, Any] | None:
    """What an MCP tool declares about itself, for a host to say in plain words what a call does.

    ``server`` and ``name`` identify the tool; ``title``, ``description`` and ``serverTitle`` are
    the server's own words for people, present only where the server declares them; ``readOnly``
    and ``destructive`` are how the call was judged for approval (the person's marks and the
    tool's annotations). Nothing here grants anything: it only describes the call.
    """
    if not isinstance(metadata, Mapping):
        return None
    server = metadata.get("mcp_server") or metadata.get("mcp_server_id")
    name = metadata.get("mcp_tool") or metadata.get("mcp_tool_id")
    if not (isinstance(server, str) and server and isinstance(name, str) and name):
        return None
    tool: dict[str, Any] = {"server": server, "name": name}
    for field, key in (
        ("title", "mcp_tool_title"),
        ("description", "mcp_tool_description"),
        ("serverTitle", "mcp_server_title"),
    ):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            tool[field] = value.strip()
    tool["readOnly"] = metadata.get("access") == "read"
    tool["destructive"] = metadata.get("destructive") is True
    return tool


#: Approval metadata that makes a request one-time: it asks every call, or this one needs a fresh
#: explicit decision (sensitive files, folders outside the workspace, destructive actions).
_FRESH_DECISION_FLAGS = (
    "always_ask_person",
    "mandatory_explicit_approval",
    "allow_for_session_disabled",
)


def _collapsed(text: str) -> str:
    return " ".join(text.split())


def _chunk(kind: str, text: str) -> dict[str, Any]:
    return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}


def _title(activity: Any) -> str:
    target = activity.target
    return f"{activity.display_title}: {target}" if target else activity.display_title


def _arguments(preview: Any) -> dict[str, Any] | None:
    """The tool's arguments when the event carries them whole (long ones are cut short)."""
    if not isinstance(preview, str) or not preview:
        return None
    try:
        value = json.loads(preview)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _bounded(text: str) -> str:
    if len(text) <= MAX_TOOL_TEXT_CHARS:
        return text
    return text[: MAX_TOOL_TEXT_CHARS - 1] + "…"
