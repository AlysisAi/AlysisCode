"""How the model is shown its plan while it works, at the lowest token cost.

The plan is never re-sent on every request: that would cost tokens and break prompt caching.
It is shown at the end of the conversation only, at four moments:

1. when it changes: the tool result itself (ids and statuses, see ``plan_tool.tool_result``);
2. after compaction or a resume: one full block (:func:`plan_block`), when the cached prefix has
   been rebuilt anyway;
3. while working: a short reminder of the unfinished steps (:func:`plan_reminder`) once enough
   text has piled up since the model last saw the plan (:class:`PlanReminderPolicy`);
4. when a new user message arrives and steps are unfinished: one line for that turn
   (:func:`plan_turn_line`), so a correction lands in the plan.

The block is a user-role message the host marks as its own (:data:`HOST_CONTEXT_KEY`), so the
compactor never pins it as the user's words. It is found again by how its content starts
(:func:`is_plan_message`), never by a new message key: hosts strip only the keys they know before
a request, and some providers refuse fields they don't know. The reminder and the turn line are
never kept in the conversation: they are added at the end of one request only.

Status words are the tool's enum values; step and requirement text is the model's own, in the
user's language, and is shown as written.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .plan_state import PlanState, PlanStatus

PLAN_BLOCK_TAG = "task_plan"
# When the model is reminded of its plan. What makes a model lose the plan is how much text has
# piled up on top of it, not how many rounds passed: one round can add 300 tokens or 30,000.
# Tuned later on the stale-plan rate; the same for every model.
PLAN_REMINDER_ROUNDS = 8
PLAN_REMINDER_TOKENS = 20_000
PLAN_REMINDER_MIN_ROUNDS = 4
# The key the host sets on a user-role message it wrote itself
# (``agent.llm_calls.TOOL_CONTEXT_MESSAGE_KEY``). Not imported, so this module stays light.
HOST_CONTEXT_KEY = "alysis_tool_context"

_OPENING = f"<{PLAN_BLOCK_TAG} "


def plan_block(state: PlanState) -> str | None:
    """The whole plan: requirements first, then every step with its id and status."""
    if state.is_empty:
        return None
    lines = [f'<{PLAN_BLOCK_TAG} revision="{state.revision}">']
    if state.constraints:
        # The model wrote this list from the user's messages; it is not the user's own words.
        lines.append("Requirements you recorded from the user's messages:")
        lines.extend(f"{item.id} {item.text}" for item in state.constraints)
    if state.items:
        lines.append("Steps:")
        lines.extend(f"{item.id} [{item.status.value}] {item.text}" for item in state.items)
    lines.append(f"</{PLAN_BLOCK_TAG}>")
    return "\n".join(lines)


def plan_reminder(state: PlanState) -> str | None:
    """The unfinished steps only, and a line asking to keep the plan true."""
    unfinished = state.unfinished
    if not unfinished:
        return None
    lines = [f'<{PLAN_BLOCK_TAG} revision="{state.revision}" part="unfinished">']
    lines.extend(f"{item.id} [{item.status.value}] {item.text}" for item in unfinished)
    lines.append(f"</{PLAN_BLOCK_TAG}>")
    lines.append(
        f"{state.done} of {state.total} steps done. If the plan no longer matches the work, "
        "update it."
    )
    return "\n".join(lines)


def plan_turn_line(state: PlanState) -> str | None:
    """One line for the start of a turn while steps are unfinished."""
    if not state.unfinished:
        return None
    current = [item for item in state.items if item.status is PlanStatus.IN_PROGRESS]
    working = "; ".join(f"{item.id} {item.text}" for item in current)
    in_progress = f" In progress: {working}." if working else ""
    return (
        f"Plan revision {state.revision}: {state.done} of {state.total} steps done."
        f"{in_progress} If this message changes the task, update the plan."
    )


def plan_message(text: str) -> dict[str, Any]:
    """A plan block or reminder as a message the host wrote itself."""
    return {"role": "user", "content": text, HOST_CONTEXT_KEY: True}


def is_plan_message(message: Any) -> bool:
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    return isinstance(content, str) and content.startswith(_OPENING)


@dataclass
class PlanReminderPolicy:
    """When the model is due a reminder of its unfinished steps.

    Due once ``rounds`` tool rounds, or ``tokens`` tokens of appended conversation, have passed
    since the model last saw the plan, and never before ``min_rounds`` rounds. A round in which the
    model called the tool counts as seeing it, as does a block or a reminder. Nothing is due while
    every step is finished or there is no plan.
    """

    rounds: int = PLAN_REMINDER_ROUNDS
    tokens: int = PLAN_REMINDER_TOKENS
    min_rounds: int = PLAN_REMINDER_MIN_ROUNDS
    rounds_since_seen: int = 0
    tokens_since_seen: int = 0

    def seen(self) -> None:
        self.rounds_since_seen = 0
        self.tokens_since_seen = 0

    def after_tool_round(
        self, state: PlanState, *, plan_tool_called: bool, appended_tokens: int = 0
    ) -> str | None:
        """Count one finished tool round and what it appended; return the reminder when due."""
        if plan_tool_called:
            self.seen()
            return None
        self.rounds_since_seen += 1
        self.tokens_since_seen += max(0, int(appended_tokens))
        if self.rounds_since_seen < self.min_rounds:
            return None
        if self.rounds_since_seen < self.rounds and self.tokens_since_seen < self.tokens:
            return None
        reminder = plan_reminder(state)
        if reminder is not None:
            self.seen()
        return reminder
