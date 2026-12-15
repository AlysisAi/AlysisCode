"""ACP handoff with real worker custody, a durable queue and an in-process model."""

from __future__ import annotations

import json
import threading

import pytest

from tests.test_acp_session_load import _Engine, _Model, _said
from tests.test_acp_session_load import workspace as workspace


def _prompt(session_id, text):
    return {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}


def _cancel(engine, session_id):
    notice = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}}
    engine._to_agent.write(json.dumps(notice) + "\n")
    engine._to_agent.flush()


def _check_and_flush(agent, session_id, monkeypatch):
    """Observe one job check and everything it queued, including the ACP finish marker."""
    drained = threading.Event()
    on_event = agent._on_event

    def dispatch(event):
        if event["type"] == "test.after_check":
            agent._events.put({"type": "test.after_finish"})
        elif event["type"] == "test.after_finish":
            drained.set()
        else:
            on_event(event)

    monkeypatch.setattr(agent, "_on_event", dispatch)
    agent._events.put({"type": "acp.check_job", "session_id": session_id})
    agent._events.put({"type": "test.after_check"})
    assert drained.wait(10)


@pytest.fixture
def held_loaded_turn(workspace, monkeypatch):
    saved = _Engine(workspace, monkeypatch, _Model("Recorded."))
    try:
        session_id = saved.call("session/new", saved.setup("Remember."))["sessionId"]
        saved.ask(session_id, "remember amber")
    finally:
        saved.close()

    model = _Model("Answer.")
    engine = _Engine(workspace, monkeypatch, model)
    held, release = threading.Event(), threading.Event()
    bridge = engine.agent._bridge
    drain = bridge._drain_prompt_queue

    def hold_worker(session):
        job = session.active_job
        if job and job.thread is threading.current_thread() and not held.is_set():
            assert job.status == "completed" and job.worker_reserved
            held.set()
            assert release.wait(30)
        drain(session)

    try:
        engine.call("session/load", {"sessionId": session_id, **engine.setup("Recall.")})
        monkeypatch.setattr(bridge, "_drain_prompt_queue", hold_worker)
        request = engine.request("session/prompt", _prompt(session_id, "recall amber"))
        assert held.wait(10)
        _check_and_flush(engine.agent, session_id, monkeypatch)
        yield engine, session_id, request, model, release
    finally:
        release.set()
        engine.close()


def _attempts(engine, session_id):
    rows = engine.agent._bridge._prompt_queue.list(session_id=session_id)
    return [(row.payload["message"], row.attempts) for row in rows]


def test_loaded_session_hands_off_once_the_terminal_worker_releases(held_loaded_turn):
    engine, session_id, request, model, release = held_loaded_turn
    # The qualified late cancel and premature request are processed in wire order.
    _cancel(engine, session_id)
    early = engine.answer(engine.request("session/prompt", _prompt(session_id, "too soon")))
    replies = [m for m in engine.out.messages if m.get("id") == request]
    assert replies == [], (replies, early)
    assert early["error"]["code"] == -32602, early
    assert not engine.agent._bridge._sessions[session_id].active_job.cancellation_event.is_set()

    release.set()
    assert engine.answer(request)["result"]["stopReason"] == "end_turn"
    assert engine.ask(session_id, "next")["stopReason"] == "end_turn"
    assert [_said(messages, "user")[-1] for messages in model.requests] == ["recall amber", "next"]
    assert _said(model.requests[-1], "user")[-3:] == ["remember amber", "recall amber", "next"]
    assert _attempts(engine, session_id) == [
        ("remember amber", 1),
        ("recall amber", 1),
        ("next", 1),
    ]
    assert sum(m.get("id") == request for m in engine.out.messages) == 1


def test_a_stuck_terminal_worker_gets_a_bounded_error_and_keeps_ownership(held_loaded_turn):
    engine, session_id, request, model, _release = held_loaded_turn
    reply = engine.answer(request)
    assert reply["result"]["stopReason"] == "end_turn", reply
    refused = engine.answer(engine.request("session/prompt", _prompt(session_id, "too soon")))
    assert refused["error"]["message"] == "Session transition is still settling."
    assert [_said(messages, "user")[-1] for messages in model.requests] == ["recall amber"]
    assert _attempts(engine, session_id) == [("remember amber", 1), ("recall amber", 1)]
    assert sum(m.get("id") == request for m in engine.out.messages) == 1


def test_missing_readiness_snapshot_cannot_publish_end_turn(held_loaded_turn, monkeypatch):
    engine, session_id, request, model, _release = held_loaded_turn
    bridge = engine.agent._bridge
    # The release's readiness signal: session.status names the job while its worker holds it.
    status = engine.agent._call("session.status", {"session_id": session_id})
    assert status["active_job"] is not None
    session_status = bridge._session_status

    def without_readiness(request):
        result = session_status(request)
        result.pop("active_job", None)
        return result

    monkeypatch.setattr(bridge, "_session_status", without_readiness)
    engine.agent._events.put({"type": "acp.check_job", "session_id": session_id})
    assert engine.answer(request)["result"]["stopReason"] == "end_turn"
    assert len(model.requests) == 1
    assert _attempts(engine, session_id) == [("remember amber", 1), ("recall amber", 1)]


def test_running_model_keeps_ownership_and_accepts_cancel(workspace, monkeypatch):
    model = _Model("Done.")
    entered, finish = threading.Event(), threading.Event()
    chat = model.chat

    def blocked_chat(**kwargs):
        entered.set()
        assert finish.wait(15)
        return chat(**kwargs)

    monkeypatch.setattr(model, "chat", blocked_chat)
    engine = _Engine(workspace, monkeypatch, model)
    try:
        session_id = engine.call("session/new", engine.setup("Wait."))["sessionId"]
        first = engine.request("session/prompt", _prompt(session_id, "first"))
        assert entered.wait(10)
        other = engine.answer(engine.request("session/prompt", _prompt(session_id, "overlap")))
        assert other["error"]["code"] == -32602
        bridge = engine.agent._bridge
        original = bridge._sessions[session_id].agent_session
        job = bridge._sessions[session_id].active_job
        _cancel(engine, session_id)
        assert job.cancellation_event.wait(10)
        assert job.worker_reserved and job.status == "cancellation_requested"
        finish.set()
        assert engine.answer(first)["result"]["stopReason"] == "cancelled"
        assert len(model.requests) == 1
        assert len(bridge._prompt_queue.list(session_id=session_id)) == 1
        agent = bridge._sessions[session_id].agent_session
        assert agent is original and agent.client is model
        assert engine.ask(session_id, "continue")["stopReason"] == "end_turn"
        assert engine.agent._bridge is bridge
        assert bridge._sessions[session_id].agent_session is agent
        assert agent.client is model
        assert len(model.requests) == 2
    finally:
        finish.set()
        engine.close()
