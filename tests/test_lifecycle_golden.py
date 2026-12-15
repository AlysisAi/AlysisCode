"""Replay scripted real turns against ordered session-event and provider-call traces."""

import threading
from contextlib import closing
from functools import wraps
from pathlib import Path

import pytest
import test_agent_loop_event_emission as emission
import test_agent_loop_forced_summary as budget
import test_agent_loop_review_approval as approval
import test_empty_response_stall as empty
import test_lifecycle_turn_pack as turns
import test_mid_turn_steering_turn_loop as steering
import test_session_reopen as resume
from lifecycle_offline import lifecycle_offline as lifecycle_offline
from test_subagent_mode_parity import ScriptedClient

from alysis_code.agent.session import AgentSession
from alysis_code.cancellation import CooperativeCancellationError, EventCancellationToken
from alysis_code.session_store import SessionStore
from alysis_code.surface import NoopSurface


def cancelled(root):
    event = threading.Event()
    client = ScriptedClient([turns.reply("Interrupted.")], on_call=lambda index: event.set())
    with closing(turns.session_for(root, client, NoopSurface())) as session:
        with pytest.raises(CooperativeCancellationError, match="cancelled_by_user"):
            session.run_turn(
                "Inspect the directory.", cancellation_token=EventCancellationToken(event)
            )
    assert event.is_set()


SCENARIOS = {
    "plain_finish": emission.test_run_turn_streaming_assistant_text_emits_events_and_legacy,
    "tool_success": emission.test_run_turn_tool_success_emits_lifecycle_events_and_legacy,
    "tool_error": emission.test_run_turn_tool_failure_emits_failed_completion_event,
    "empty_reply": empty.test_stall_is_detected_at_the_threshold_during_a_turn,
    "cancel": cancelled,
    "steer": steering.test_steer_note_reaches_the_next_model_request,
    "compaction": turns.test_lc05_steered_correction_reaches_provider_after_compaction,
    "subagent": emission.test_run_turn_serializes_same_batch_review_subagents,
    "denied_approval": approval.test_run_turn_stops_without_retry_when_approval_declined,
    "stagnation_stop": budget.test_exploration_stagnation_budget_end_emits_generic_forced_summary,
    "resume": resume.test_a_reopened_session_sees_its_whole_conversation_and_writes_on_in_its_own_log,
    "continuation": turns.test_lc08_continuation_emits_one_final_reply,
    "approval_retry": turns.test_lc09_deny_then_grant_runs_once,
    "multiple_steers": steering.test_multiple_mid_turn_notes_arrive_in_order,
    "streamed_tool": emission.test_run_turn_streaming_tool_call_executes_after_stream_finishes,
}

FIXTURES = Path(__file__).parent / "fixtures" / "lifecycle_traces"


def record(name, tmp_path, monkeypatch):
    trace = []
    append = SessionStore.append

    @wraps(append)
    def observed_append(store, event_type, payload, **kwargs):
        result = append(store, event_type, payload, **kwargs)
        detail = payload.get("name") if event_type in {"tool_call", "tool_result"} else None
        trace.append(f"event {event_type}" + (f" {detail}" if detail else ""))
        return result

    monkeypatch.setattr(SessionStore, "append", observed_append)
    run_turn = AgentSession.run_turn
    observed = []

    def watch(client, label):
        if any(client is other for other in observed):
            return
        observed.append(client)
        chat = client.chat

        @wraps(chat)
        def observed_chat(*args, **kwargs):
            trace.append(f"model {label}")
            return chat(*args, **kwargs)

        monkeypatch.setattr(client, "chat", observed_chat)

    watched_surfaces = set()

    def watch_surface(surface):
        for method_name in dir(type(surface)):
            if not method_name.startswith(("emit_", "on_")) and method_name != "request_approval":
                continue
            owner = next(cls for cls in type(surface).__mro__ if method_name in vars(cls))
            original = getattr(owner, method_name)
            if not callable(original) or (owner, method_name) in watched_surfaces:
                continue
            watched_surfaces.add((owner, method_name))

            @wraps(original)
            def callback(instance, *args, _name=method_name, _original=original, **kwargs):
                detail = ""
                if _name == "emit_tool_call_completed":
                    detail = f" success={args[1]}"
                trace.append(f"surface {_name}{detail}")
                return _original(instance, *args, **kwargs)

            monkeypatch.setattr(owner, method_name, callback)

    @wraps(run_turn)
    def observed_turn(session, *args, **kwargs):
        watch_surface(session.surface)
        watch(session.client, "turn")
        if name == "compaction":
            watch(session.conversation_compactor.compactor_client, "compaction")
        trace.append("run_turn")
        try:
            return run_turn(session, *args, **kwargs)
        finally:
            trace.append("end_turn")

    monkeypatch.setattr(AgentSession, "run_turn", observed_turn)
    arguments = {}
    if name == "subagent":
        arguments["monkeypatch"] = monkeypatch
    if name == "stagnation_stop":
        arguments["one_shot_execution"] = True
    SCENARIOS[name](tmp_path, **arguments)
    assert "model turn" in trace
    return trace


@pytest.mark.parametrize("name", SCENARIOS)
def test_golden_trace(name, tmp_path, monkeypatch):
    actual = record(name, tmp_path, monkeypatch)
    assert actual == (FIXTURES / f"{name}.golden.txt").read_text().splitlines()
