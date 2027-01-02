"""Running Alysis Owls turns with a controlled search and model."""

import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from alysis_code.acp.owl_corrections import OwlCorrections
from alysis_code.agent.steering import MID_TURN_USER_MESSAGE_PREFIX
from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_owl_reload import send, setup
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace

REQUEST = "Compare Mercury, Venus, Earth, Mars and Jupiter in a table."
CHANGE = "Just Earth and Mars, please. Use kilometres."
TABLE = "| Planet | Radius in km |\n|---|---:|\n| Earth | 6371 |\n| Mars | 3390 |"
CORRECT = "_alysis/owls/correct"


def correction(sid, **extra):
    return (
        dict(sessionId=sid, owlId="juniper", turnId="planets", sendId="change", text=CHANGE) | extra
    )


class Search(_Model):
    def __init__(self):
        super().__init__(TABLE)
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def lookup(self, **kwargs):
        self.started.set()
        assert self.release.wait(15)
        return {"query": kwargs["query"], "answer": "Planet sizes", "results": []}

    def chat(self, *, messages, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="",
                tool_calls=[ToolCall("sizes", "web_search", {"query": "NASA planet radii"})],
                raw={},
            )
        if MID_TURN_USER_MESSAGE_PREFIX + CHANGE not in [
            m.get("content") for m in messages if m["role"] == "user"
        ]:
            self.reply = "Here are all five of them."
        return super().chat(messages=messages)


@pytest.mark.parametrize("build_error", [False, True])
def test_change_during_search_is_read_once_in_the_same_turn(workspace, monkeypatch, build_error):
    model = Search()
    cfg = stdio_bridge.load_config()
    cfg.web_search_adapter = "ddgs"
    cfg.web_search_mode = "auto"
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: cfg)
    monkeypatch.setattr("alysis_code.agent.tools_assembly.web_search", model.lookup)
    if build_error:

        def fail_build(texts):
            if texts:
                raise ValueError("unavailable")
            return []

        monkeypatch.setattr("alysis_code.agent.turn.core.build_steer_messages", fail_build)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = engine.call("session/new", setup(engine))["sessionId"]
        request = engine.request("session/prompt", _owl_prompt(sid, "planets", REQUEST))
        try:
            assert model.started.wait(12), (
                str(model.requests[-1][-2:]) if model.requests else engine.out.messages[-3:]
            )
            original = engine.agent._sessions[sid].prompt
            for other in ({"turnId": "other"}, {"owlId": "other"}, {"text": "a" * 4001}):
                assert engine.call(CORRECT, correction(sid, **other)) == {"accepted": False}
            for _ in range(2):
                assert engine.call(CORRECT, correction(sid)) == {"accepted": True}
            assert not engine.call(CORRECT, correction(sid, text="Different words"))["accepted"]
            assert engine.agent._sessions[sid].prompt is original
        finally:
            model.release.set()
        assert "result" in engine.answer(request)
        assert model.calls == 2
        updates = engine.updates(sid)
        receipt = next(u for u in updates if u["sessionUpdate"] == "alysis_owl_corrections")
        assert updates.index(receipt) < next(
            i
            for i, u in enumerate(updates)
            if u.get("event", {}).get("type") in {"turn.done", "turn.failed", "turn.blocked"}
        )
        if build_error:
            assert receipt["read"] == receipt["unread"] == []
            assert not original.read_corrections
            return
        assert receipt["read"] == ["change"]
        assert _owl_events(engine, sid)[-1]["type"] == "turn.done"
        messages = model.requests[-1]
        assert [
            m["role"] for m in messages if m.get("content") == MID_TURN_USER_MESSAGE_PREFIX + CHANGE
        ] == ["user"]
        assert [m["role"] for m in messages if m["role"] in ("tool", "user")][-2:] == [
            "tool",
            "user",
        ]
        assert original.read_corrections == (("change", CHANGE),)
        assert not engine.call(CORRECT, correction(sid))["accepted"]
        assert _owl_events(engine, sid)[-1]["summary"] == TABLE


class FinalAnswer(_Model):
    def __init__(self):
        super().__init__("All five are ready.")
        self.started = threading.Event()
        self.release = threading.Event()

    def chat(self, *, messages, **kwargs):
        self.started.set()
        assert self.release.wait(15)
        return super().chat(messages=messages)


@pytest.mark.parametrize("stop", [False, True])
def test_last_step_returns_both_unread_ids_and_clears_the_inbox(workspace, monkeypatch, stop):
    model = FinalAnswer()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = engine.call("session/new", setup(engine))["sessionId"]
        request = engine.request("session/prompt", _owl_prompt(sid, "planets", REQUEST))
        try:
            assert model.started.wait(10)
            for key in ["one", "two"]:
                assert engine.call(CORRECT, correction(sid, sendId=key))["accepted"]
            if stop:
                send(engine, {"method": "session/cancel", "params": {"sessionId": sid}})
                assert not engine.call(CORRECT, correction(sid, sendId="late"))["accepted"]
        finally:
            model.release.set()
        assert "result" in engine.answer(request)
        assert _owl_events(engine, sid)[-1]["type"] == ("turn.stopped" if stop else "turn.done")
        updates = [u for u in engine.updates(sid) if u["sessionUpdate"] == "alysis_owl_corrections"]
        assert updates == [
            {
                "sessionUpdate": "alysis_owl_corrections",
                "turnId": "planets",
                "read": [],
                "unread": ["one", "two"],
            }
        ]
        engine.call("session/prompt", _owl_prompt(sid, "other", "What time is it?"))
        assert all(CHANGE not in str(m.get("content")) for m in model.requests[-1])


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        {},
        {"session_id": "other", "messages": [CHANGE]},
        {"session_id": "s", "messages": ["other"]},
    ],
)
def test_unproven_delivery_does_not_repeat_or_claim_read(receipt):
    record = OwlCorrections({"one": CHANGE, "two": CHANGE, "three": CHANGE})
    record.begin([CHANGE])
    record.begin([CHANGE]).read = True
    prompt = SimpleNamespace(owl=SimpleNamespace(identity=("planets", "juniper")))

    def take(*_):
        if receipt is None:
            raise RuntimeError("unavailable")
        return receipt

    status = record.finish(SimpleNamespace(session_id="s"), prompt, None, take)
    assert status["read"] == ["two"]
    assert status["unread"] == []
    assert prompt.read_corrections == (("two", CHANGE),)


def test_same_words_can_represent_different_messages():
    record = OwlCorrections({"a": CHANGE, "b": CHANGE, "c": CHANGE})
    record.begin([CHANGE])
    record.begin([CHANGE]).read = True
    prompt = SimpleNamespace(owl=SimpleNamespace(identity=("planets", "juniper")))
    result = record.finish(
        SimpleNamespace(session_id="s"),
        prompt,
        None,
        lambda *_: {"session_id": "s", "messages": [CHANGE]},
    )
    assert result["read"] == ["b"]
    assert result["unread"] == ["c"]


@pytest.mark.parametrize(
    "field", ["question_id", "approval_id", "draft_id", "connection_id", "routine"]
)
def test_corrections_never_resolve_decisions_or_join_routines(field):
    from alysis_code.acp.owl_turn import OwlTurnStream

    owl = OwlTurnStream(("planets", "juniper"), lambda _: None)
    owl.guarded = True
    setattr(owl, field, "pending")
    prompt = SimpleNamespace(owl=owl, cancel_requested=False, ended=None)
    session = SimpleNamespace(session_id="s", followup_parent=None)
    assert not OwlCorrections().accept(
        session, prompt, SimpleNamespace(), correction("s", text="Yes"), lambda *_: pytest.fail()
    )
    assert getattr(owl, field) == "pending"


@pytest.mark.parametrize(
    ("text", "taken"),
    [
        ("My wifi password: currently it is too easy, so leave it out.", True),
        ("Χρησιμοποίησε αυτό: https://files.example.com/a.pdf?token=abcdefgh12345", True),
        ("The password: Kalokairi2026! is the one to use.", True),
        ("The key: sk-" + "proj-abcdefghijklmnop1234567890 is the one to use.", False),
    ],
)
def test_a_correction_can_hold_a_password_and_never_a_key(text, taken):
    from alysis_code.acp.owl_turn import OwlTurnStream

    owl = OwlTurnStream(("planets", "juniper"), lambda _: None)
    owl.guarded = True
    prompt = SimpleNamespace(owl=owl, cancel_requested=False, ended=None, job_id="job")
    session = SimpleNamespace(session_id="s", followup_parent=None)
    steered = []

    def call(_method, params):
        steered.append(params["message"])
        return {
            "accepted": True,
            "job_id": "job",
            "session_id": "s",
            "dropped": 0,
            "truncated": False,
        }

    record = OwlCorrections()
    assert (
        record.accept(session, prompt, SimpleNamespace(), correction("s", text=text), call) is taken
    )
    assert steered == ([text] if taken else [])
