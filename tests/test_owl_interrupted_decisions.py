"""Shutdown during a pending Owl decision must neither consent nor leave a live waiter."""

from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code import hub_apps
from alysis_code.agent.llm_calls import _ZERO_ACTIVITY_DISPOSITION_SYSTEM_PROMPT
from alysis_code.agent.owl_source_content import stopped_request
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.owls_artifacts import create_output
from tests.test_acp_agent import _decision_prompt, _owl_events, _owl_prompt, _wait_owl_event
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_ide_stdio_bridge import _wait_for_job_workers
from tests.test_owl_connection_turns import REQUEST, Directory
from tests.test_owl_stream_recovery import _open
from tests.test_owl_worker_continuity import _resume

host_for = _host_fixture
workspace = _workspace_fixture


def _close_pending(host, sid):
    session = host.agent._sessions[sid]
    bridge = host.agent._bridge
    try:
        host.close()
        _wait_for_job_workers(bridge, timeout=0.5)
        assert not host.agent._permissions
    finally:
        # A failed assertion must not leave the test's waiters behind.
        session.questions.cancelled.set()
        session.drafts.cancel()
        if session.connections is not None:
            session.connections.cancel()
        _wait_for_job_workers(bridge, timeout=4)


@pytest.mark.parametrize("kind", ["draft", "connection"])
def test_eof_releases_local_review_after_cancelling_the_job(host_for, monkeypatch, kind):
    directory = Directory()
    monkeypatch.setattr(hub_apps.HubAppsClient, "from_saved_account", lambda **kw: directory)
    monkeypatch.setattr(hub_apps, "load_hub_catalogs", lambda **kw: ([], {"loaded": 0}))
    released = []

    def turn(session, message, token):
        if kind == "draft":
            result = session.surface.owl_drafts.wait(
                "send_email", "Test mail", {"to": ["Test recipient"], "body": "Hello."}
            )
        else:
            result = session.tools["connect_owl_app"].run(REQUEST)
        released.append((token.is_cancelled, result))
        token.throw_if_cancelled()
        return 0

    host = host_for(turn)
    sid, _ = _decision_prompt(host, "pending-review", apps=True)
    _wait_owl_event(host, "draft.created" if kind == "draft" else "connect.requested")
    _close_pending(host, sid)
    assert released == [(True, None if kind == "draft" else {"status": "canceled"})]


class _CardModel(_Model):
    def __init__(self, tool):
        super().__init__("8")
        self.tool = tool
        self.reviews = []

    def chat(self, *, messages, **kwargs):
        # A reply classification is separate from resuming the interrupted task.
        if messages[0].get("content") == _ZERO_ACTIVITY_DISPOSITION_SYSTEM_PROMPT:
            self.reviews.append(messages)
            return LLMResponse(content="ANSWER", tool_calls=[], raw={})
        reply = super().chat(messages=messages, **kwargs)
        if len(self.requests) == 1:
            return LLMResponse(content="", tool_calls=[self.tool], raw={})
        return reply


def _card_request(host, sid, kind):
    prompt = _owl_prompt(sid, "review-turn", "Review the reminder before saving it.")
    prompt["_meta"]["alysis"]["owlTurn"]["decisionCards"] = 1
    request_id = host.request("session/prompt", prompt)
    if kind == "question":
        card = _wait_owl_event(host, "question.asked")
        command = {"type": "question.answer", "questionId": card["questionId"], "optionId": "1"}
    else:
        card = _wait_owl_event(host, "approval.requested")
        command = {
            "type": "approval.decide",
            "approvalId": card["approvalId"],
            "decision": "allowOnce",
        }
    return request_id, {"sessionId": sid, "turnId": "review-turn", "command": command}


def _stop(host, sid, request_id):
    cancel = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}
    host._to_agent.write(json.dumps(cancel) + "\n")
    host._to_agent.flush()
    assert host.answer(request_id)["result"]["stopReason"] == "cancelled"
    assert _owl_events(host, sid)[-1]["type"] == "turn.stopped"


@pytest.mark.parametrize("kind", ["question", "approval"])
@pytest.mark.parametrize("stop", [False, True])
def test_pending_choice_cannot_cross_a_restart_or_block_the_next_prompt(
    workspace, monkeypatch, kind, stop
):
    root = Path(os.environ["ALYSIS_DATA_DIR"]) / "owl-outputs"
    file = {"name": "reminder.txt", "summary": "Reminder", "text": "Original"}
    path = root / create_output(root, "juniper", file)["path"]
    tool = (
        ToolCall(
            "choose",
            "ask_owl_question",
            {
                "question": "Save this weekday reminder?",
                "options": ["Save it", "Change the time", "Don't save it"],
            },
        )
        if kind == "question"
        else ToolCall("save", "make_owl_file", {**file, "replace": True, "text": "Replacement"})
    )
    first = _CardModel(tool)
    with closing(_Engine(workspace, monkeypatch, first)) as old:
        sid, _ = _open(old)
        request_id, stale = _card_request(old, sid, kind)
        if stop:
            _stop(old, sid, request_id)
        _close_pending(old, sid)
    assert len(first.requests) == 1 and path.read_text() == "Original"
    model = _CardModel(tool)
    with closing(_Engine(workspace, monkeypatch, model)) as new:
        _resume(new, sid)
        assert not model.requests and not _owl_events(new, sid)
        if stop:
            history = new.agent._bridge._sessions[sid].agent_session.messages
            # Stop retains the person's words once as inert history. Neither
            # the pending question nor permission to replace a file survives.
            request = "Review the reminder before saving it."
            retained = [m for m in history if request in str(m.get("content"))]
            assert len(retained) == 1
            assert retained[0]["role"] == "user"
            assert retained[0]["content"] == stopped_request(request, None)["content"]
            assert "Save this weekday reminder?" not in repr(history)
            assert "Replacement" not in repr(history)
            assert not any(m.get("tool_calls") or m.get("role") == "tool" for m in history)
        assert new.call("_alysis/owls/command", stale) == {"accepted": False}
        request_id, fresh = _card_request(new, sid, kind)
        assert fresh != stale
        assert new.call("_alysis/owls/command", stale) == {"accepted": False}
        assert len(model.requests) == 1 and path.read_text() == "Original"
        _stop(new, sid, request_id)
        new.call("session/prompt", _owl_prompt(sid, "next-turn", "What is four plus four?"))
        assert _owl_events(new, sid)[-1]["summary"] == "8"
        assert len(model.requests) == 2 and path.read_text() == "Original"
        assert len(model.reviews) <= 1
        for review in model.reviews:
            assert review[1:] == [{"role": "user", "content": "8"}]
