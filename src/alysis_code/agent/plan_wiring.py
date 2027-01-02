"""How a session uses its plan: the tool, what the model is shown and when, resume and hosts.

The turn loop and the resume paths call the module functions below at one line each. Every one
is a no-op for a session without a plan (the setting off, a subagent, a sensitive session, a host
that supplies its own tools), so with the setting off nothing a model or a host sees changes.

What the model is shown, and where (see ``plan_context`` for the texts):

- after compaction or a resume, one block at the end of the rebuilt conversation, in place of any
  older one. The cached prefix was rebuilt at that point anyway;
- at the start of a turn with unfinished steps, one line, in the request that answers the new
  message only; and after enough work without seeing the plan, a reminder of the unfinished
  steps, in one request. Both are added at the very end of a request as user-role text and are
  never kept in the conversation, so every byte before them is the same with or without them.
  They are not system messages: some providers move every system message into the system
  prompt, in front of the cached conversation.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from ..llm.metadata import REQUEST_ONLY_MESSAGE_KEY
from .plan_context import (
    HOST_CONTEXT_KEY,
    PlanReminderPolicy,
    is_plan_message,
    plan_block,
    plan_message,
    plan_turn_line,
)
from .plan_state import PlanState, restore_plan_from_events
from .plan_tool import (
    PLAN_TOOL_NAME,
    PlanStore,
    plan_tool_def,
    plan_tool_enabled,
    plan_tool_offered,
)
from .tool_definition import ToolDef

# The session.create flag with which a desktop host asks for ``plan_updated`` events.
PLAN_HOST_OPT_IN = "plan"
# The surface attribute that flag sets, as ``host_renders_next_steps`` does for next steps.
HOST_RENDERS_PLAN = "host_renders_plan"
# The typed count R5 records in the turn's outcome.
OUTCOME_UNFINISHED_KEY = "plan_unfinished_steps"


class PlanWiring:
    """One top-level session's plan, and what its turn loop shows the model."""

    def __init__(self, *, record: Any) -> None:
        # The host surface is read when the plan changes: a host may replace a session's surface.
        self._surface_of: Callable[[], Any] = lambda: None
        self.store = PlanStore(record=record, notify=self._notify)
        self.reminders = PlanReminderPolicy()
        self._turn_line: str | None = None
        self._reminder: str | None = None
        # How much of the conversation the reminder rule has already counted.
        self._counted = 0

    def bind(self, session: Any) -> None:
        self._surface_of = lambda: getattr(session, "surface", None)

    # -- the tool --------------------------------------------------------------------------

    def tool_defs(self) -> dict[str, ToolDef]:
        return {PLAN_TOOL_NAME: plan_tool_def(self.store)}

    # -- the turn loop ---------------------------------------------------------------------

    def turn_started(self, messages: list[dict[str, Any]]) -> None:
        self._turn_line = plan_turn_line(self.store.state)
        self._reminder = None
        self._counted = len(messages)

    def request_suffix(self, request: list[dict[str, Any]]) -> list[dict[str, Any]]:
        extra = [text for text in (self._turn_line, self._reminder) if text]
        if not extra:
            return request
        return [
            *request,
            *({"role": "user", "content": text, REQUEST_ONLY_MESSAGE_KEY: True} for text in extra),
        ]

    def after_tool_round(self, messages: list[dict[str, Any]], tool_names: Iterable[str]) -> None:
        from ..request_estimation import estimate_message_tokens

        appended = messages[self._counted :] if self._counted <= len(messages) else messages
        self._counted = len(messages)
        plan_tool_called = PLAN_TOOL_NAME in set(tool_names)
        # The turn line goes with the request that answers the new message only. Repeated at the
        # end of every round it would sit inside each round's cache write, where the next round,
        # with more conversation before it, could never reuse it.
        self._turn_line = None
        self._reminder = self.reminders.after_tool_round(
            self.store.state,
            plan_tool_called=plan_tool_called,
            appended_tokens=estimate_message_tokens(appended),
        )

    def rebuilt(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The conversation after compaction or a resume: one current block at its end."""
        kept = [message for message in messages if not _host_plan_message(message)]
        block = plan_block(self.store.state)
        if block is not None:
            kept.append(plan_message(block))
            self.reminders.seen()
        self._reminder = None
        self._counted = len(kept)
        return kept

    # -- resume ----------------------------------------------------------------------------

    def resume(
        self, messages: list[dict[str, Any]], events: Iterable[Any], *, other_log: bool
    ) -> tuple[list[dict[str, Any]], PlanState | None]:
        """Take the plan a saved log ends with: the conversation with its block, and the plan.

        ``other_log`` is a resume of another session's log into this one: the plan is recorded
        here first, so this log stands alone. A log write that fails raises, as resume does.
        """
        events = list(events)
        if other_log:
            restored = restore_plan_from_events(events)
            if restored is not None:
                self.store.adopt(restored)
        else:
            restored = self.store.restore(events)
        rebuilt = self.rebuilt(messages)
        if restored is not None:
            self.store.show("resumed")
        return rebuilt, restored

    # -- outcome ---------------------------------------------------------------------------

    def outcome_fields(self) -> dict[str, int]:
        state = self.store.state
        if not state.items:
            return {}
        return {OUTCOME_UNFINISHED_KEY: len(state.unfinished)}

    # -- hosts -----------------------------------------------------------------------------

    def _notify(self, state: PlanState, source: str) -> None:
        surface = self._surface_of()
        if getattr(surface, HOST_RENDERS_PLAN, False) is not True:
            return
        emit = getattr(surface, "emit_plan_updated", None)
        if callable(emit):
            emit(state.host_payload(source=source))


def _host_plan_message(message: Any) -> bool:
    # A block the host wrote; a user's own message that happens to start the same way stays.
    return is_plan_message(message) and message.get(HOST_CONTEXT_KEY) is True


def new_plan_wiring(
    *,
    cfg: Any,
    record: Any,
    subagent_depth: int,
    runtime_kind: Any,
    host_supplies_tools: bool,
) -> PlanWiring | None:
    """The plan for a new session, or None when this session gets no plan tool."""
    if host_supplies_tools or not plan_tool_offered(
        enabled=plan_tool_enabled(cfg), subagent_depth=subagent_depth, runtime_kind=runtime_kind
    ):
        return None
    return PlanWiring(record=record)


def _wiring(session: Any) -> PlanWiring | None:
    wiring = getattr(session, "plan_wiring", None)
    return wiring if isinstance(wiring, PlanWiring) else None


# One-line entry points for the turn loop and the resume paths. Each does nothing without a plan.


def plan_bind(session: Any, wiring: PlanWiring | None) -> None:
    """Keep a new session's plan on it (``session.plan_wiring``); None for no plan."""
    session.plan_wiring = wiring
    if wiring is not None:
        wiring.bind(session)


def plan_tool_defs_for(session: Any) -> dict[str, ToolDef]:
    """The plan tool for a rebuild of the session's tools (a mode or model switch)."""
    wiring = _wiring(session)
    return {} if wiring is None else wiring.tool_defs()


def plan_turn_started(session: Any) -> None:
    if (wiring := _wiring(session)) is not None:
        wiring.turn_started(session.messages)


def plan_request_suffix(session: Any, request: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wiring = _wiring(session)
    return request if wiring is None else wiring.request_suffix(request)


def plan_after_tool_round(session: Any, tool_names: Iterable[str]) -> None:
    if (wiring := _wiring(session)) is not None:
        wiring.after_tool_round(session.messages, tool_names)


def plan_after_compaction(session: Any) -> None:
    if (wiring := _wiring(session)) is not None:
        session.messages[:] = wiring.rebuilt(session.messages)


def plan_after_clear(session: Any) -> None:
    """A cleared conversation takes its plan with it, as its log does."""
    if (wiring := _wiring(session)) is not None:
        wiring.store.reset()
        wiring.rebuilt([])


def plan_resume(
    session: Any, events: Iterable[Any], *, other_log: bool = False
) -> dict[str, Any] | None:
    """Restore the plan on a resume; its host payload when the log had one, for a host that
    is not listening yet (ACP sends it after the load)."""
    wiring = _wiring(session)
    if wiring is None:
        return None
    session.messages[:], restored = wiring.resume(session.messages, events, other_log=other_log)
    return None if restored is None else wiring.store.state.host_payload(source="resumed")


def plan_outcome_fields(session: Any) -> dict[str, int]:
    wiring = _wiring(session)
    return {} if wiring is None else wiring.outcome_fields()
