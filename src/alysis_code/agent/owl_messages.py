"""Owl conversation messages share the normal final-answer review path."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..llm.types import LLMResponse
from .tool_definition import ToolDef

SEND = "send_owl_message"
GUIDANCE = """Use send_owl_message for each message to the person in this conversation.
When the latest message needs no lookup or work (something you can answer, advise on, suggest,
draft, rewrite or translate from the conversation), reply with just the final answer at once:
no lookup, search or read comes before it. When starting work, immediately
send one ack in the language of the person's latest message, a single sentence naming the first step. Start that step in
the same response when possible. Only send an update after a meaningful finding changes
what the person knows. Skip plans, routine progress, retries and duplicate updates.
An intention to check something is an ack. Run the check before sending final. Send final
on its own with the result, what prevented it or a needed clarification. Never mention tools,
helpers, internal identifiers, paths or logs. Never promise a change before it is verified.
Use the separate decision cards for questions and approvals. Never send private notes."""

NOTE_UNFOLLOWED = (
    "Your reply was not shown yet. Your opening message to the person named the step you would "
    "take first, and no step has run in this turn since then. Reply again."
)
RESULT_UNFOLLOWED = (
    "Your reply was not shown yet. It says this turn produced a result, and no step in this turn "
    "produced one. Reply again."
)
# An owl's reply is shown once it is finished, and only the last one: no part of a cut-off reply is.
CUT_REPLY_UNSEEN = (
    "Your unfinished response was not shown and will not be. The person sees only your next "
    "answer, so write the whole answer again, shorter, from its beginning, not only the rest."
)


def message_tool(surface: Any) -> ToolDef:
    def send(args: dict) -> dict:
        kind, text = args.get("kind"), args.get("text")
        if kind not in ("ack", "update") or not isinstance(text, str) or not text.strip():
            return {"error": "Send the final answer by itself after the work."}
        surface.emit_owl_progress_note(kind, text)
        return {"received": True}

    return ToolDef(
        name=SEND,
        description=(
            "Send one chat message. Use ack for a first step. Send final alone only with "
            "the result, a limitation or a needed clarification. Never end with a promise to check."
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["ack", "update", "final"]},
                "text": {"type": "string"},
            },
            "required": ["kind", "text"],
            "additionalProperties": False,
        },
        run=send,
        metadata={"eager_schema": True, "read_only_context": True},
    )


def final_message(response: LLMResponse) -> LLMResponse:
    """A final message is an answer proposal, never a receipt or a side effect."""
    if len(response.tool_calls) != 1:
        return response
    call = response.tool_calls[0]
    if call.name != SEND or call.arguments.get("kind") != "final":
        return response
    text = call.arguments.get("text")
    if not isinstance(text, str) or not text.strip() or set(call.arguments) != {"kind", "text"}:
        return response
    return replace(response, content=text.strip(), tool_calls=[], provider_metadata=None, raw={})
