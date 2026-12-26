"""Host-owned approval evidence, independent of model history compaction.

Whole user instructions are retained. Visible assistant text and tool observations
are evidence, never authority. If instructions cannot fit, automatic review stops
instead of silently removing a restriction from an otherwise valid grant.
"""

from __future__ import annotations

import json
from collections import deque
from typing import Any

from ..command_redaction import COMMAND_FIELDS, CommandShell
from ..ide.protocol import command_redactor, secret_text_redactor
from ..logging_redaction import redact_log_text

MAX_INSTRUCTION_CHARS = 96_000
MAX_EVIDENCE_CHARS = 24_000
MAX_EVIDENCE_ITEM_CHARS = 6_000
# How much of an older answer stays beside the reply to it: its end, where a question stands.
KEPT_ANSWER_END_CHARS = 400


class ReviewContextError(ValueError):
    pass


def safe_text(value: Any) -> str:
    """``value`` as text, or as JSON when it isn't one, without the secrets in it."""
    return safe_action(value)[0]


def safe_action(value: Any, *, shell: CommandShell | None = None) -> tuple[str, bool]:
    """``safe_text`` of ``value``, and whether what is hidden in one of its commands can be more
    than a secret's value, so that nobody can judge the action by this text."""
    hide = secret_text_redactor()
    hide_in_command = command_redactor(shell=shell)
    unclear = False

    def each_text(item: Any, field: str = "") -> Any:
        nonlocal unclear
        if isinstance(item, str):
            if field not in COMMAND_FIELDS:
                return hide(item)
            command = hide_in_command(item)
            unclear = unclear or command.unclear
            return command.text
        if isinstance(item, list):
            return [each_text(part, field) for part in item]
        if isinstance(item, dict):
            return {hide(key): each_text(part, key) for key, part in item.items()}
        return item

    if isinstance(value, str):
        return redact_log_text(hide(value)), False
    # Each text by itself, before it is JSON: there a line break is two ordinary characters and
    # the text ends with a quote, and both would count as part of a secret's value. The next line
    # of a command lost its first word that way.
    plain = json.loads(json.dumps(value, ensure_ascii=False, default=str))
    text = redact_log_text(json.dumps(each_text(plain), ensure_ascii=False))
    return text, unclear


def _size(entry: dict[str, Any]) -> int:
    return len(json.dumps(entry, ensure_ascii=False))


def message_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("display_content", "content"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, list):
            return "\n".join(
                str(part.get("text") or "")
                for part in value
                if isinstance(part, dict) and part.get("type") in {"text", "input_text"}
            ).strip()
    return ""


def user_message_text(payload: Any) -> str | None:
    """What the user wrote in a logged message, or None when that can't be told for certain.

    Read from the message itself where a host put more around it: what an older version noted
    as the user's words may have come from an attached file.
    """
    from .prompt_context import DESKTOP_CONTEXT_PREFIXES, certain_user_instruction

    content = payload.get("content") if isinstance(payload, dict) else None
    if isinstance(content, str) and content.lstrip().startswith(DESKTOP_CONTEXT_PREFIXES):
        return certain_user_instruction(content)
    return message_text(payload)


class ApprovalContext:
    def __init__(self) -> None:
        self.cursor = 0
        self.user_revision = 0
        self.instructions: list[dict[str, Any]] = []
        self.instruction_chars = 0
        self.instructions_complete = True
        self.instructions_certain = True
        self.evidence: deque[dict[str, Any]] = deque()
        self.evidence_chars = 0
        self.evidence_omitted = False
        self.last_assistant: dict[str, Any] | None = None

    def refresh(self, session: Any) -> bool:
        events_since = getattr(getattr(session, "store", None), "events_since", None)
        if not callable(events_since):
            raise ReviewContextError("The conversation evidence is unavailable.")
        events, cursor = events_since(self.cursor)
        revision = self.user_revision
        for index, event in enumerate(events, self.cursor):
            kind = event.get("type")
            payload = event.get("payload")
            if not isinstance(payload, dict):
                continue
            source = event.get("event_id") or str(index)
            if kind in {"user_message", "user_question_response"}:
                text = (
                    user_message_text(payload)
                    if kind == "user_message"
                    else safe_text(
                        {
                            key: payload[key]
                            for key in ("request_id", "status", "answers")
                            if key in payload
                        }
                    )
                )
                if text is None:
                    self.instructions_certain = False
                    self.user_revision += 1
                    continue
                if not text:
                    continue
                self.user_revision += 1
                instruction = {"source": source, "order": index, "text": safe_text(text)}
                if kind == "user_question_response" and payload.get("question_evidence"):
                    instruction["question_evidence"] = safe_text(payload["question_evidence"])
                # Preserve the question that gives meaning to an ordinary "yes".
                # It stays explicitly untrusted, and never grants access by itself.
                if self.last_assistant is not None:
                    instruction["preceding_assistant_evidence"] = self.last_assistant
                size = _size(instruction)
                if self.instructions_complete and self._make_room(size):
                    self.instructions.append(instruction)
                    self.instruction_chars += size
                else:
                    self.instructions_complete = False
            elif kind in {"assistant_message", "tool_call", "tool_result", "approval_review"}:
                if kind == "assistant_message":
                    # Only surfaced text; never hidden reasoning or provider metadata.
                    text = safe_text(message_text(payload))
                elif kind == "tool_call":
                    text = safe_text(
                        {
                            k: payload[k]
                            for k in ("name", "arguments", "tool_call_id")
                            if k in payload
                        }
                    )
                elif kind == "tool_result":
                    text = safe_text(
                        {k: payload[k] for k in ("name", "result", "tool_call_id") if k in payload}
                    )
                else:
                    text = safe_text(payload)
                if not text:
                    continue
                entry = {"source": source, "order": index, "kind": kind, "text": text}
                if len(text) > MAX_EVIDENCE_ITEM_CHARS:
                    # Never turn a partial script or question into apparent full evidence.
                    entry["text"] = "[Whole observation omitted: exceeds the evidence budget.]"
                    entry["omitted"] = True
                    self.evidence_omitted = True
                if kind == "assistant_message":
                    self.last_assistant = entry
                size = len(json.dumps(entry, ensure_ascii=False))
                self.evidence.append(entry)
                self.evidence_chars += size
                while self.evidence_chars > MAX_EVIDENCE_CHARS:
                    self.evidence_chars -= len(
                        json.dumps(self.evidence.popleft(), ensure_ascii=False)
                    )
                    self.evidence_omitted = True
        self.cursor = cursor
        return self.user_revision != revision

    def _make_room(self, size: int) -> bool:
        """Whether ``size`` more fits beside the person's instructions.

        The assistant texts kept with them only explain a reply, so the oldest of those give way
        first. A long chat would otherwise run out of room with every instruction still short.
        Their ends stay as long as there is room: "yes" to "shall I ask you before I publish?"
        is the person's own limit, and it says nothing without the question.
        """
        for kept in (KEPT_ANSWER_END_CHARS, 0):
            for instruction in self.instructions:
                if self.instruction_chars + size <= MAX_INSTRUCTION_CHARS:
                    return True
                evidence = instruction.get("preceding_assistant_evidence", {})
                text = evidence.get("text") or evidence.get("text_end") or ""
                if len(text) <= kept:
                    continue
                self.instruction_chars -= _size(instruction)
                instruction["preceding_assistant_evidence"] = {
                    "omitted": True,
                    **({"text_end": text[-kept:]} if kept else {}),
                }
                self.instruction_chars += _size(instruction)
                self.evidence_omitted = True
        return self.instruction_chars + size <= MAX_INSTRUCTION_CHARS

    def payload(self) -> dict[str, Any]:
        if not self.instructions_complete:
            raise ReviewContextError(
                "The complete user instructions exceed the review budget; a person must review this action."
            )
        if not self.instructions_certain:
            raise ReviewContextError(
                "The user's own words can't be told apart from quoted text in one of the messages; "
                "a person must review this action."
            )
        return {
            "user_instructions": self.instructions,
            "untrusted_evidence": list(self.evidence),
            "evidence_omitted": self.evidence_omitted,
        }
