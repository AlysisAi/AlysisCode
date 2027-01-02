"""The plan reaches the hosts, and comes back after a resume on both reopen paths.

- Desktop bridge: ``plan_updated`` events only for a session that opted in
  (``session.create`` with ``plan``), and they are in the ``session.getEvents`` replay. A
  ``session.resume`` of a long chat (LC-02: 501 messages, the app's ``max_messages`` 500) gives
  the next request the plan and its requirement even though the replay cut the head off.
- ACP: the standard ``plan`` update whenever the model changes the plan, and once more after
  ``session/load`` brings the conversation back (LC-12 on the ACP path).

The engine, its bridge and its ACP agent are real; the model is a script.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace

import pytest
from test_acp_session_load import _Engine
from test_acp_session_load import workspace as _workspace_fixture
from test_ide_stdio_bridge import _json_lines, _send_bridge_request, _wait_for_job_workers
from test_session_reopen import _session

from alysis_code.agent.plan_context import PLAN_BLOCK_TAG
from alysis_code.agent.plan_state import PLAN_UPDATED_EVENT
from alysis_code.agent.plan_tool import PLAN_TOOL_ENV, PLAN_TOOL_NAME
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.llm.types import LLMResponse, LLMUsage, ToolCall

workspace = _workspace_fixture

ASK = "Διόρθωσε τον αναλυτή ημερομηνιών."
STEPS = ("Διάβασε τον αναλυτή ημερομηνιών", "Πρόσθεσε δοκιμές για UTC")
REQUIREMENT = "Η μορφή εξόδου μένει ίδια"
PLAN_ARGS = {"items": [{"text": text} for text in STEPS], "constraints": [REQUIREMENT]}
NEXT = "Continue."
APP_MAX_MESSAGES = 500


@pytest.fixture(autouse=True)
def _plan_setting_on(monkeypatch):
    monkeypatch.setenv(PLAN_TOOL_ENV, "on")


class _Model:
    """Plans when the user asks ``ASK`` (once per ask); answers everything else."""

    temperature = 0.2

    def __init__(self) -> None:
        self.model = "test-model"
        self.requests: list[list[dict]] = []

    def chat(self, *, messages, **_kwargs):
        self.requests.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        contents = [m.get("content") for m in messages]
        if ASK in contents:
            after_ask = messages[len(contents) - contents[::-1].index(ASK) :]
            if not any(m.get("role") == "tool" for m in after_ask):
                call = ToolCall(id="plan-1", name=PLAN_TOOL_NAME, arguments=PLAN_ARGS)
                return LLMResponse(content="", tool_calls=[call], raw={})
        return LLMResponse(content="Εντάξει.", tool_calls=[], raw={})


def _blocks(request: list[dict]) -> list[str]:
    return [
        str(m.get("content"))
        for m in request
        if m.get("role") == "user" and str(m.get("content") or "").startswith(f"<{PLAN_BLOCK_TAG} ")
    ]


def _next_request(model: _Model) -> list[dict]:
    requests = [r for r in model.requests if any(m.get("content") == NEXT for m in r)]
    assert requests, "no request for the next message"
    return requests[0]


def _check_plan_came_back(request: list[dict]) -> None:
    (block,) = _blocks(request)
    assert REQUIREMENT in block
    assert all(step in block for step in STEPS)
    # The block is the last of the restored conversation, right before the new message.
    contents = [m.get("content") for m in request]
    assert contents.index(block) + 1 == contents.index(NEXT)


class _Bridge:
    def __init__(self, workspace, monkeypatch, model: _Model) -> None:
        monkeypatch.setattr("alysis_code.agent.session._make_session_llm_client", lambda **_: model)
        self.out = io.StringIO()
        self.bridge = StdioBridge(stdout=self.out)
        self.workspace = workspace

    def call(self, method: str, **params):
        reply = _send_bridge_request(self.bridge, self.out, method, params)
        assert reply["ok"], reply
        return reply["result"]

    def create(self, **params) -> str:
        return self.call(
            "session.create",
            workspace=str(self.workspace),
            mode="readonly",
            session_dir=str(self.workspace / "sessions"),
            **params,
        )["session_id"]

    def send(self, session_id: str, message: str) -> None:
        self.call("chat.send", session_id=session_id, message=message)
        _wait_for_job_workers(self.bridge)

    def plan_events(self, session_id: str) -> tuple[list[dict], list[dict]]:
        """The plan events written to the host, and those ``session.getEvents`` replays."""
        sent = [e for e in _json_lines(self.out) if e.get("type") == PLAN_UPDATED_EVENT]
        replay = self.call("session.getEvents", session_id=session_id)["events"]
        return sent, [e for e in replay if e.get("type") == PLAN_UPDATED_EVENT]

    def close(self) -> None:
        self.bridge.close()


@pytest.mark.parametrize("opted_in", [False, True])
def test_the_desktop_gets_plan_events_only_when_it_asked(workspace, monkeypatch, opted_in):
    bridge = _Bridge(workspace, monkeypatch, _Model())
    try:
        session_id = bridge.create(**({"plan": True} if opted_in else {}))
        bridge.send(session_id, ASK)
        sent, replayed = bridge.plan_events(session_id)
    finally:
        bridge.close()

    if not opted_in:
        assert sent == [] and replayed == []
        return
    (event,) = sent
    assert replayed == [event]
    payload = event["payload"]
    assert payload["source"] == "model"
    assert [item["text"] for item in payload["items"]] == list(STEPS)
    assert payload["constraints"] == [{"id": "c1", "text": REQUIREMENT}]
    assert payload["unfinished"] == 2


def _seed_long_chat(workspace, *, session_id: str) -> None:
    """A saved chat whose plan was made at the start, then 501 messages of conversation."""
    seed = _session(workspace, session_id, _Model())
    try:
        assert seed.run_turn(ASK) == 0
        for index in range(250):
            seed.store.append("assistant_message", {"content": f"answer {index}"})
            seed.store.append("user_message", {"content": f"question {index}"})
    finally:
        seed.close()


@pytest.mark.parametrize("same_session", [True, False], ids=["app-chat", "other-session"])
def test_lc02_a_bounded_desktop_resume_brings_the_plan_back(workspace, monkeypatch, same_session):
    _seed_long_chat(workspace, session_id="retained")
    model = _Model()
    bridge = _Bridge(workspace, monkeypatch, model)
    try:
        session_id = bridge.create(
            plan=True, **({"session_id": "retained"} if same_session else {})
        )
        resumed = bridge.call(
            "session.resume",
            session_id=session_id,
            target_session_id="retained",
            max_messages=APP_MAX_MESSAGES,
            emit_history=False,
        )
        bridge.send(session_id, NEXT)
        sent, replayed = bridge.plan_events(session_id)
    finally:
        bridge.close()

    # The replay was cut: the ask and the plan call are not in what came back.
    assert resumed["bounded"] is True
    assert resumed["history_count_total"] > APP_MAX_MESSAGES
    request = _next_request(model)
    assert ASK not in [m.get("content") for m in request]
    _check_plan_came_back(request)
    # The host was shown the plan it resumed.
    assert [e["payload"]["source"] for e in sent] == ["resumed"]
    assert replayed == sent


class _CountingModel(_Model):
    """Its provider says how large each request was."""

    def chat(self, **kwargs):
        usage = LLMUsage(9_000, 5, 9_005, input_tokens_scope="request")
        return replace(super().chat(**kwargs), usage=usage)


@pytest.mark.parametrize("asked", [ASK, NEXT], ids=["with-a-plan", "without"])
@pytest.mark.parametrize("cut", [False, True])
def test_a_desktop_chat_opened_again_and_again_keeps_the_providers_count(
    workspace, monkeypatch, asked, cut
):
    bridge = _Bridge(workspace, monkeypatch, _CountingModel())
    try:
        bridge.send(bridge.create(plan=True, session_id="retained"), asked)
        # The next message was still unanswered when the app closed.
        bridge.bridge._sessions["retained"].agent_session.store.append(
            "user_message", {"content": "Μια μεγάλη ερώτηση."}
        )
    finally:
        bridge.close()
    for _time in range(3):
        bridge = _Bridge(workspace, monkeypatch, _CountingModel())
        try:
            session_id = bridge.create(plan=True, session_id="retained")
            limit = {"max_messages": 2} if cut else {}
            bridge.call(
                "session.resume", session_id=session_id, target_session_id="retained", **limit
            )
            session = bridge.bridge._sessions[session_id].agent_session
            measured, messages = session.request_context_measurement, list(session.messages)
        finally:
            bridge.close()
        if cut:
            # The provider counted messages this chat no longer has.
            assert measured is None
            continue
        assert measured.input_tokens == 9_000
        since = messages[len(measured.persistent_message_signatures) :]
        blocks = _blocks(messages)
        assert [message["content"] for message in since] == ["Μια μεγάλη ερώτηση.", *blocks]
        assert len(blocks) == (asked == ASK)


def test_lc12_acp_shows_the_plan_on_change_and_after_load(workspace, monkeypatch):
    first = _Engine(workspace, monkeypatch, _Model())
    try:
        session_id = first.call("session/new", first.setup("Plan your work."))["sessionId"]
        first.ask(session_id, ASK)
        changed = [u for u in first.updates(session_id) if u["sessionUpdate"] == "plan"]
    finally:
        first.close()

    (update,) = changed
    assert [e["content"] for e in update["entries"]] == list(STEPS)
    assert {e["status"] for e in update["entries"]} == {"pending"}
    assert update["_meta"]["alysis"]["constraints"] == [{"id": "c1", "text": REQUIREMENT}]

    model = _Model()
    second = _Engine(workspace, monkeypatch, model)
    try:
        load_id = second.request(
            "session/load", {"sessionId": session_id, **second.setup("Plan your work.")}
        )
        loaded = second.answer(load_id)
        assert "error" not in loaded, loaded
        after_load = [u for u in second.updates(session_id) if u["sessionUpdate"] == "plan"]
        answer_index = second.out.messages.index(loaded)
        plan_index = max(
            i
            for i, m in enumerate(second.out.messages)
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "plan"
        )
        second.ask(session_id, NEXT)
    finally:
        second.close()

    assert after_load == [update]
    # Sent as part of the load, before the load is answered.
    assert plan_index < answer_index
    _check_plan_came_back(_next_request(model))
