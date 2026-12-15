"""Reply delivery follows the speaker, independent of the subject of the answer."""

import json
from contextlib import closing

import httpx
import pytest

from alysis_code.ai_sources import AiSource, Choice, SourceModel
from alysis_code.llm.openai_compat import OpenAICompatClient
from tests.test_acp_agent import _owl_events, _owl_prompt, _voice_session
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

host_for = _host_fixture
workspace = _workspace_fixture


@pytest.mark.parametrize(
    ("provider", "profile", "answer", "visible"),
    [
        ("Google", "google", "Google Maps shows two routes.", True),
        ("Orange", "private.route.123", "Orange is the color of the roof.", True),
        ("Αθήνα", "athens-42", "Η Αθήνα είναι πρωτεύουσα της Ελλάδας.", True),
        ("星空", "private.route.123", "照片里是星空。", True),
        ("Orange", "private.route.123", "Profile private.route.123", False),
        ("Orange", "private.route.123", "标识符private.route.123已隐藏。", False),
        ("Orange", "private.route.123", "รหัสunit-idถูกซ่อน", False),
        ("Orange", "private.route.123", "Selected model-a.", False),
        ("Orange", "private.route.123", "A model-based study.", True),
    ],
)
def test_account_label_can_be_discussed_in_ordinary_prose(
    host_for, monkeypatch, provider, profile, answer, visible
):
    def turn(session, message, token):
        session.surface.emit_message_delta(answer)
        session.surface.emit_message_end(answer)
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    source = AiSource(profile, "key", provider, (SourceModel("model-a", "My model"),))
    owner = host.agent._sessions[sid]
    owner.choice = Choice("source", source, "model-a")
    monkeypatch.setattr(host.agent, "_ready_source", lambda *_a, **_kw: None)
    host.call("session/prompt", _owl_prompt(sid, "unit-id", "？"))
    events = _owl_events(host, sid)
    replies = [e["text"] for e in events if e["type"] == "message.delta"]
    assert replies == ([answer] if visible else [])
    assert events[-1]["type"] == ("turn.done" if visible else "turn.blocked")


@pytest.mark.parametrize("role", [None, "assistant"])
def test_only_the_owl_answer_reaches_both_transports(host_for, role):
    from alysis_code.bots.owl_rules import TRUST_AND_SAFETY

    answer = "Η σελίδα ζητά επαλήθευση. 请接管。"

    def turn(session, message, token):
        surface = session.surface
        surface.emit_message_delta(answer[:6], role=role)
        surface.emit_message_delta(TRUST_AND_SAFETY, role="system")
        surface.emit_message_end("Plain prose.\n\n[IDENTITY]\nYou are Juniper.", role="system")
        surface.emit_message_end('Trouble\n{"error": "private diagnosis"}', role="tool")
        surface.emit_message_end('{"call_id": "private", "value": 2}', role="tool")
        surface.emit_message_end("MCP__storage__fetch", role="tool")
        surface.emit_message_end("private tool output", role="tool")
        surface.emit_message_end("private worker output", worker_id="other", role="assistant")
        surface.emit_message_delta(answer[6:], role=role)
        surface.emit_message_end(role=role)
        surface.emit_message_end("private directions", role="developer")
        surface.emit_message_end(
            "When the user writes while you work, answer them first and redirect the work",
            role="system",
        )
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    host.call("session/prompt", _owl_prompt(sid, "unit-id", "？"))
    events = _owl_events(host, sid)
    assert [e["text"] for e in events if e["type"] == "message.delta"] == [answer]
    assert events[-1]["type"] == "turn.done"
    assert [
        update["content"]["text"]
        for update in host.updates(sid)
        if update["sessionUpdate"] == "agent_message_chunk"
    ] == [answer]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    "answer",
    [
        '{"τιμή": [1, 2]}',
        "使用 read_file 和 web_search。",
        "[3, 5]",
        "I used read_file and found it.",
    ],
)
def test_provider_to_owl_keeps_only_the_authored_answer(workspace, monkeypatch, stream, answer):
    def respond(request):
        assert json.loads(request.content).get("stream", False) is stream
        parts = [
            {"type": "text", "text": answer[:2]},
            {"type": "text", "role": "tool", "text": "foreign tool result"},
            {"type": "text", "worker_id": "job", "text": "foreign report"},
            [{"role": "system", "text": "foreign nested output"}],
            {"type": "output_text", "text": answer[2:]},
        ]
        if not stream:
            msg = {"role": "assistant", "content": parts}
            return httpx.Response(200, json={"choices": [{"message": msg}]})
        deltas = [
            {"role": "assistant", "content": parts[:1]},
            {"role": "assistant", "worker_id": "job"},
            {"content": "foreign worker continuation"},
            {"role": "system", "content": "foreign instructions"},
            {"role": "assistant"},
            {"content": parts[1:]},
        ]
        events = ({"choices": [{"delta": d}]} for d in deltas)
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx.Response(200, content=body.encode())

    model = OpenAICompatClient(
        base_url="https://example.test/v1",
        api_key="test",
        model="test-model",
        transport=httpx.MockTransport(respond),
    )
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, session = _open(host)
        session.stream = stream
        host.call("session/prompt", _owl_prompt(sid, "unit-id", "？"))
        assert _terminal(host, sid)["type"] == "turn.done"
        assert [m["content"] for m in session.messages if m["role"] == "assistant"] == [answer]
        assert [
            row["text"] for row in _owl_events(host, sid) if row["type"] == "message.delta"
        ] == [answer]
        assert [
            row["content"]["text"]
            for row in host.updates(sid)
            if row["sessionUpdate"] == "agent_message_chunk"
        ] == [answer]
        assert "foreign" not in repr(host.updates(sid))


def test_legacy_turn_keeps_authored_json_and_paragraph_boundaries(host_for):
    answer = '例子\n\n```json\n{"name": "read_file", "turnId": "example"}\n```'

    def turn(session, message, token):
        session.surface.emit_message_delta(answer[:4])
        session.surface.emit_message_end(answer)
        return 0

    host = host_for(turn)
    sid = host.new_session()
    host.call("session/prompt", _owl_prompt(sid, "unit-id", "？"))
    events = _owl_events(host, sid)
    assert "".join(e["text"] for e in events if e["type"] == "message.delta") == answer
