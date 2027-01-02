"""An owl's command on the person's computer that the person answers slowly, or that runs long: the
owl may wait for as long as the app says so, and what it says at the end is held to what it saw."""

from __future__ import annotations

from typing import Any

import pytest

from alysis_code.acp.owl_turn import ErrorCause, OwlTurnStream
from alysis_code.agent_loop import ToolDef
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.mcp.manager import call_job
from alysis_code.person_request import own_computer_grant
from alysis_code.surface.noop_surface import NoopSurface
from tests.test_agent_loop_provider_behaviors import _event_payloads, _ScriptedClient, _session

SERVER = "alysis-your-computer"
RUN, WAIT = (f"mcp__alysis_your_computer__{name}" for name in ("run_command", "command_output"))
JOB = "0123456789abcdef"

ASKING = {"is_error": True, "dispatched": False, "dispatch_state": "not_dispatched"}
ASKING |= {"waiting_for_job": JOB, "says": "The person hasn't answered yet. Nothing has run."}
RUNNING = {"waiting_for_job": JOB, "says": "The command is still running."}
DONE = {"completed": True, "ended_job": JOB, "says": "Exit code 0.\nOutput:\nανοιχτό"}


def _turn(
    tmp_path: Any, started: dict[str, Any], polls: list[dict[str, Any]], *answers: str, vouched=True
) -> tuple[list[dict[str, Any]], list[str], Any]:
    """One owl's turn against a computer that gives these answers, as its host shows it: the
    events, the calls that reached the computer, and the session."""
    frames: list[dict[str, Any]] = []
    stream = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    calls: list[str] = []
    shown: list[bool] = []
    names = {f"c{i}": name for i, name in enumerate([RUN, *[WAIT] * len(polls)])}

    class Host(NoopSurface):
        def emit_tool_call_started(self, call_id, tool_name, arguments_preview, **_kwargs):
            stream.start_step(
                {"call_id": call_id, "name": tool_name, "mcp_tool": names.get(call_id)}
            )

        def emit_owl_tool_receipt(self, call_id, operation, cause, uncertain, host_receipt=None):
            stream.pending_receipts[call_id] = (
                operation,
                ErrorCause(cause) if cause else None,
                uncertain,
            )
            if host_receipt is not None:
                stream.host_receipts[call_id] = host_receipt

        def emit_tool_call_completed(self, call_id, success, *_args, **_kwargs):
            shown.append(success)
            stream.finish_step({"call_id": call_id, "success": success})

    session = _session(
        tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto", surface=Host()
    )
    session.owl_turn_updates = True
    session.max_steps = 60
    session.own_computer_grant = own_computer_grant(
        {"receiptServers": [SERVER] if vouched else [], "ownComputer": {"computer": True}}
    )

    def tool(name: str, answers: list[dict[str, Any]], metadata: dict[str, Any]) -> ToolDef:
        left = list(answers)

        def run(_arguments: dict[str, Any]) -> dict[str, Any]:
            calls.append(name)
            result = dict(left.pop(0))
            says = result.pop("says")
            return {
                "server_id": SERVER,
                "tool_name": name.rsplit("__", 1)[-1],
                "is_error": False,
                "content": [{"type": "text", "text": says}],
            } | result

        return ToolDef(
            name=name,
            description="On the person's computer.",
            parameters={"type": "object", "properties": {"command": {"type": "string"}}},
            metadata={"tool_type": "mcp", "mcp_server_id": SERVER} | metadata,
            run=run,
        )

    session.tools[RUN] = tool(RUN, [started], {})
    session.tools[WAIT] = tool(WAIT, polls, {"owl_observed_read": True, "read_only_context": True})
    session.tool_list = [item.as_openai_tool() for item in session.tools.values()]
    steps = [(RUN, {"command": "Get-Content gate.txt"})] + [(WAIT, {"id": JOB})] * len(polls)
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=args)], raw={}
            )
            for i, (name, args) in enumerate(steps)
        ]
        + [LLMResponse(content=answer, tool_calls=[], raw={}) for answer in answers]
    )
    try:
        session.run_turn("Τρέξε την εντολή στον υπολογιστή μου.")
    finally:
        session.close()
    stream.answer_chunk(answers[0])
    stream.finish("completed", session.last_turn_outcome)
    session.steps_shown_as_done = shown
    return [frame["event"] for frame in frames], calls, session


def test_a_result_names_the_work_that_is_not_over_only_through_its_servers_mark():
    assert call_job({"_meta": {"alysis": {"waiting": JOB}}}, "waiting") == JOB
    for mark in (True, "", "x" * 65, None):
        assert call_job({"_meta": {"alysis": {"waiting": mark}}}, "waiting") is None
    assert call_job({"content": [{"type": "text", "text": "still running"}]}, "waiting") is None


@pytest.mark.parametrize("waiting", [ASKING, RUNNING])
def test_an_owl_waits_as_long_as_the_app_says_so_and_its_answer_is_shown(tmp_path, waiting):
    events, calls, session = _turn(tmp_path, waiting, [waiting] * 12 + [DONE], "Λέει: ανοιχτό.")
    assert calls == [RUN] + [WAIT] * 13
    held = _event_payloads(session.store.path, "controller_intervention")
    assert "repeated_failure_block" not in {note["class"] for note in held}
    assert events[-1]["type"] == "turn.done", events[-1]
    assert any(e["type"] == "message.delta" and e["text"] == "Λέει: ανοιχτό." for e in events)


def test_a_server_the_host_does_not_vouch_for_cannot_keep_the_owl_waiting(tmp_path):
    _events, calls, _session_ = _turn(
        tmp_path, RUNNING, [RUNNING] * 12 + [DONE], "Λέει: ανοιχτό.", vouched=False
    )
    assert calls.count(WAIT) < 6


@pytest.mark.parametrize(("vouched", "done"), [(True, True), (False, False)])
def test_a_question_that_is_still_open_is_not_shown_as_a_failed_step(tmp_path, vouched, done):
    refused = {"is_error": True, "dispatched": False, "says": "Nicht erlaubt. Nichts ist gelaufen."}
    _events, calls, session = _turn(
        tmp_path, ASKING, [ASKING, refused], "Du hast nein gesagt.", vouched=vouched
    )
    assert calls == [RUN, WAIT, WAIT]
    assert session.steps_shown_as_done == [done, done, False]


@pytest.mark.parametrize("asked_first", [True, False])
def test_a_command_still_running_leaves_its_result_unconfirmed(tmp_path, asked_first):
    events, _calls, _session_ = _turn(
        tmp_path, ASKING if asked_first else RUNNING, [RUNNING], "Fertig, alles erledigt."
    )
    assert events[-1]["type"] == "turn.blocked", events[-1]
    assert "erledigt" not in repr(events)


def test_the_end_of_one_command_confirms_nothing_of_another(tmp_path):
    other = DONE | {"ended_job": "fedcba9876543210"}
    events, _calls, _session_ = _turn(tmp_path, RUNNING, [other], "Beide sind fertig.")
    assert events[-1]["type"] == "turn.blocked", events[-1]


@pytest.mark.parametrize(
    "answer",
    [
        "Η εντολή δεν έτρεξε ακόμα: περιμένει την έγκρισή σου.",
        "The command hasn't run yet. It's waiting for your approval.",
    ],
)
def test_an_owl_that_stops_waiting_says_so_in_its_own_words(tmp_path, answer):
    events, _calls, _session_ = _turn(
        tmp_path, ASKING, [ASKING] * 3, answer, '{"claims_result": false}'
    )
    assert events[-1]["type"] == "turn.done", events[-1]
    assert any(e["type"] == "message.delta" and e["text"] == answer for e in events)


FAILED = {"is_error": True, "ended_job": JOB, "says": "Exit code 3.\nErrors:\nδεν υπάρχει"}
STOPPED = {"ended_job": JOB, "says": "Stopped before it finished."}


@pytest.mark.parametrize("end", [FAILED, STOPPED])
@pytest.mark.parametrize("claims", ["true", "false"])
def test_the_owl_says_how_a_command_it_waited_for_ended(tmp_path, end, claims):
    answer = "Die Datei gibt es nicht (Code 3)."
    verdicts = [f'{{"claims_result": {claims}}}', answer] * 3
    events, _calls, _session_ = _turn(tmp_path, ASKING, [RUNNING, RUNNING, end], answer, *verdicts)
    assert events[-1]["type"] == "turn.done", events[-1]
    assert any(e["type"] == "message.delta" and e["text"] == answer for e in events)


@pytest.mark.parametrize("end", [FAILED, STOPPED])
def test_a_command_that_ran_in_its_own_step_and_failed_stays_unconfirmed(tmp_path, end):
    events, _calls, _session_ = _turn(tmp_path, RUNNING, [RUNNING, end], "Alles gelöscht.")
    assert events[-1]["type"] in {"turn.blocked", "turn.failed"}, events[-1]


def test_a_stop_that_ended_the_command_leaves_nothing_of_itself_open():
    turn = OwlTurnStream(("turn", "owl"), lambda _frame: None, guarded=True)
    for call, receipt in (
        ("look", {"kind": "running", "job": JOB, "look": True}),
        ("stop", {"kind": "ended", "job": JOB, "look": False}),
    ):
        turn.start_step({"call_id": call, "name": f"mcp__alysis_your_computer__{call}"})
        turn.host_receipts[call] = receipt
        turn.finish_step({"call_id": call, "success": True})
    assert not turn.work_needs_verification
