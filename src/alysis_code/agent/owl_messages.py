"""Owl conversation messages share the normal final-answer review path."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..bots.owl_system import ROUTINE_QUIET
from ..llm.types import LLMResponse
from .owl_outcome_check import REPLY_AGAIN
from .tool_definition import ToolDef

SEND = "send_owl_message"
GUIDANCE = """Your reply itself is the final answer to the person: it needs no tool to reach them.
When the latest message needs no lookup or work (something you can answer, advise on, suggest,
draft, rewrite or translate from the conversation), reply with just the final answer at once:
no lookup, search or read comes before it. When starting work, immediately
send one ack with send_owl_message in the language of the person's latest message, a single sentence naming the first step. Start that step in
the same response when possible. Only send an update after a meaningful finding changes
what the person knows. Skip plans, routine progress, retries and duplicate updates.
An intention to check something is an ack. Run the check before the final answer. As soon as
the steps showed the result, or what prevents it, answer: don't look again at what they said.
Never mention tools, helpers, internal identifiers, paths or logs. Never promise a change before it is verified.
Use the separate decision cards for questions and approvals. Never send private notes."""

NOTE_UNFOLLOWED = (
    "Your reply was not shown yet. Your opening message to the person named the step you would "
    "take first, and no step has run in this turn since then. " + REPLY_AGAIN
)
RESULT_UNFOLLOWED = (
    "Your reply was not shown yet. It says this turn produced a result, and no step in this turn "
    "produced one. " + REPLY_AGAIN
)
# A routine's run that ends as quiet with no step in it. A run may need none (the date it runs on can
# settle it), so the owl that has read this says itself whether that is so.
QUIET_UNLOOKED = (
    f"This run isn't ended yet. {ROUTINE_QUIET} says that the run confirmed there is nothing to "
    "report, and no step has run in it. An earlier run's result says nothing about now. If the "
    "instruction needs anything looked at or done, do that now with your tools and then report. "
    f"Reply {ROUTINE_QUIET} again only if what came with this run, such as its date, already "
    "settles that there is nothing to do and nothing to report."
)
# An owl's reply is shown once it is finished, and only the last one: no part of a cut-off reply is.
CUT_REPLY_UNSEEN = (
    "Your unfinished response was not shown and will not be. The person sees only your next "
    "answer, so write the whole answer again, shorter, from its beginning, not only the rest."
)


def answer_held_back(found: str) -> str:
    """``found`` is what the host's check of the reply names (acp/owl_text.held_back)."""
    if not found:
        return (
            "Your reply was not shown yet, because it is nothing but a raw value or record. "
            "Write it again with a sentence that says what it is, and the value in a code block."
        )
    return (
        f"Your reply was not shown yet, because it contains {found}. The person can't be shown "
        "that. Write the whole reply again without it, in plain words and in the same language."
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
            "Send one chat message while you work. Send an ack in the same response as the first "
            "step's own tool call, never alone: each response more is waiting time. An update "
            "tells a finding that changes what the person knows. The final answer is your reply, "
            "not this tool, and never a promise to check."
        ),
        parameters={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["ack", "update"]},
                "text": {"type": "string"},
            },
            "required": ["kind", "text"],
            "additionalProperties": False,
        },
        run=send,
        metadata={"eager_schema": True, "read_only_context": True},
    )


def final_message(response: LLMResponse) -> LLMResponse:
    """The answer, also where a model sends it with the tool for messages on the way."""
    if len(response.tool_calls) != 1:
        return response
    call = response.tool_calls[0]
    if call.name != SEND or call.arguments.get("kind") != "final":
        return response
    text = call.arguments.get("text")
    if not isinstance(text, str) or not text.strip() or set(call.arguments) != {"kind", "text"}:
        return response
    return replace(response, content=text.strip(), tool_calls=[], provider_metadata=None, raw={})
