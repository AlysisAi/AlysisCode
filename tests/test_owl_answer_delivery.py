"""Only the intended foreground answer or background report reaches Owl chat."""

import json
from contextlib import closing
from threading import Event

import pytest

from alysis_code.acp.owl_activity import OwlActivity, Worker
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.acp.updates import SessionUpdates
from alysis_code.agent.owl_messages import CUT_REPLY_UNSEEN
from alysis_code.agent.owl_outcome_check import RESULT_CHECK_INSTRUCTIONS
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.cancellation import note_progress
from alysis_code.llm.types import LLMOutputLimitError, LLMResponse, ToolCall
from tests.test_acp_agent import _delegate, _owl_events, _owl_prompt, _voice_session
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

host_for = _host_fixture
workspace = _workspace_fixture


def test_the_host_hears_that_the_model_answers_before_anything_is_shown(workspace, monkeypatch):
    called, streams, finish = Event(), Event(), Event()

    class Slow(_Model):
        def chat(self, *, cancellation_token=None, **kwargs):
            called.set()
            assert streams.wait(30)
            # What every provider does for each piece it receives, a thought or a tool argument too.
            note_progress(cancellation_token)
            assert finish.wait(30)
            return LLMResponse(content="Η απάντηση είναι μεγάλη.", tool_calls=[], raw={})

    with closing(_Engine(workspace, monkeypatch, Slow(""))) as host:
        sid, _ = _open(host)

        def heard():
            return [u for u in host.updates(sid) if u.get("presence", {}).get("answering")]

        request = host.request("session/prompt", _owl_prompt(sid, "slow", "Γράψε μου κάτι μεγάλο."))
        try:
            assert called.wait(30)
            assert heard() == []
            streams.set()
            host.out.wait_for(
                lambda m: (
                    (m.get("params", {}).get("update") or {}).get("presence", {}).get("answering")
                )
            )
            assert not any(e["type"] == "message.delta" for e in _owl_events(host, sid))
        finally:
            streams.set()
            finish.set()
        host.answer(request)
        assert len(heard()) == 1 and heard()[0]["turnId"] == "slow"
        assert _terminal(host, sid)["type"] == "turn.done"


@pytest.mark.parametrize("flow", ["short", "retry", "discovery", "search", "missing"])
def test_direct_answer_follows_only_public_progress(workspace, monkeypatch, flow):
    request = "Μόνο το αποτέλεσμα, παρακαλώ."
    answer = {
        "discovery": "Δεν βρήκα διαθέσιμη εφαρμογή.",
        "search": "Τα εισιτήρια κοστίζουν 12 €.",
        "missing": "Δεν μπόρεσα να ελέγξω τη σελίδα.",
    }.get(flow, "533")
    lookups = {
        "discovery": ["tool_search"],
        "search": ["tool_search", "web_search"],
        "missing": ["web_fetch"],
    }.get(flow, [])
    note = "Ελέγχω τα εισιτήρια."
    calls = []
    checks = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
                # Only a tool search ran, or a lookup that failed before doing anything: the
                # Engine reads whether the answer claims a result.
                checks.append(messages[-1]["content"])
                return LLMResponse(content='{"claims_result": false}', tool_calls=[], raw={})
            i = len(calls)
            calls.append([m["content"] for m in messages if m["role"] == "user"])
            if flow == "retry":
                self._provider_retry_event_observer({"reason": "provider_throttled", "attempt": 2})
            if i < len(lookups):
                name = lookups[i]
                prelude = "Αναζητώ διαθέσιμες εφαρμογές." if name == "tool_search" else note
                tool = ToolCall(f"lookup-{i}", name, {"query": "εισιτήρια"})
                return LLMResponse(content=prelude, tool_calls=[tool], raw={})
            final = answer
            if flow == "short":
                final = (
                    f"<think>Private check.</think>\n{answer}\n<follow_ups>\n- More?\n</follow_ups>"
                )
            delta = kwargs["on_text_delta"]
            for start in range(0, len(final), 5):
                delta(final[start : start + 5])
            return LLMResponse(content=final, tool_calls=[], raw={})

    def lookup(_):
        if flow == "missing":
            return {"error": "Private diagnostic.", "recoverable": True}
        return {"results": ["12 €"]} if flow == "search" else {"tools": []}

    with closing(_Engine(workspace, monkeypatch, Model(answer))) as host:
        sid, session = _open(host)
        for name in lookups:
            session.tools[name] = ToolDef(name, name, {"type": "object"}, lookup)
        host.call("session/prompt", _owl_prompt(sid, "direct", request))
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
        assert len(calls) == len(lookups) + 1
        # The result check reads the answer beside the person's request and what a failed step said.
        failed = {"failed_steps": ["Private diagnostic."]} if flow == "missing" else {}
        assert [json.loads(check) for check in checks] == (
            [{"request": request, **failed, "reply": answer}]
            if flow in {"discovery", "missing"}
            else []
        )
        assert all(request in messages for messages in calls)
        assert "Private" not in repr(events)
        if flow == "short":
            assert [m["content"] for m in session.messages if m["role"] == "assistant"] == [answer]
        assert terminal["type"] == "turn.done", terminal
        assert not any(e["type"] == "turn.ack" for e in events)
        messages = [e for e in events if e["type"] == "message.delta"]
        # The page that didn't open: the answer that says so in its own words is the reply.
        assert [(e["kind"], e["text"]) for e in messages] == (
            [("ack", note), ("final", answer)]
            if flow in {"search", "missing"}
            else [("reply", answer)]
        )
        assert len({e["messageId"] for e in messages}) == len(messages)
        assert [e["messageId"] for e in events if e["type"] == "message.done"] == [
            e["messageId"] for e in messages
        ]
        assert [
            u["content"]["text"]
            for u in host.updates(sid)
            if u["sessionUpdate"] == "agent_message_chunk"
        ] == [answer]


@pytest.mark.parametrize("lookup_first", [False, True])
def test_a_reply_cut_off_by_its_length_limit_is_not_shown_as_its_second_half(
    workspace, monkeypatch, lookup_first
):
    """The owl is told that its first half reached nobody, so it doesn't go on from there."""
    first, rest = "Το μουσείο ανοίγει στις 9", " και κλείνει στις 5. Τη Δευτέρα είναι κλειστό."
    whole = "Ανοιχτό 9 με 5, κλειστό τη Δευτέρα."
    asked = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            asked.append(repr(messages))
            if lookup_first and len(asked) == 1:
                return LLMResponse("", [ToolCall("find", "web_search", {"query": "ώρες"})], {})
            if len(asked) == 1 + lookup_first:
                raise LLMOutputLimitError(LLMResponse(first, [], {}))
            return LLMResponse(whole if CUT_REPLY_UNSEEN in asked[-1] else rest, [], {})

    with closing(_Engine(workspace, monkeypatch, Model(whole))) as host:
        sid, session = _open(host)
        session.tools["web_search"] = ToolDef(
            "web_search", "Search.", {"type": "object"}, lambda _: {"results": ["9-5"]}
        )
        host.call("session/prompt", _owl_prompt(sid, "direct", "Πότε ανοίγει το μουσείο;"))
        events = _owl_events(host, sid)
        assert _terminal(host, sid)["type"] == "turn.done"
        assert [e["text"] for e in events if e["type"] == "message.delta"][-1:] == [whole]
        assert first not in repr(events)
        assert len(asked) == 2 + lookup_first


@pytest.mark.parametrize("background", [False, True])
@pytest.mark.parametrize(
    "raw,source",
    [
        ("```owl-source Conversation context\nPrivate detail\n```", "assistant"),
        ("tool_search returned already_available. Private detail.", "tool"),
        ("<think>Private detail", "assistant"),
        ("owlHostAction: owlCreated. Private detail.", "tool"),
        ('{"name":"Private detail"}', "system"),
    ],
)
def test_internal_output_is_never_an_answer(host_for, raw, source, background):
    def turn(session, message, token):
        if background and "start_owl_worker" in session.tools:
            return _delegate(session, "Revisa las notas.")
        session.surface.emit_message_end(raw, role=source)
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    host.call("session/prompt", _owl_prompt(sid, "check", "Revisa las notas."))
    if background:
        final = host.out.wait_for(
            lambda m: (
                m.get("params", {}).get("update", {}).get("kind")
                in {"worker.done", "worker.failed"}
            )
        )["params"]["update"]
        assert final["kind"] == "worker.failed"
    else:
        assert _terminal(host, sid)["type"] == "turn.blocked"
    assert "Private detail" not in repr(host.updates(sid))


def test_stopping_during_private_reasoning_keeps_the_earlier_receipt():
    frames = []
    turn = OwlTurnStream(("first", "juniper"), frames.append, guarded=True)
    turn.start_step({"call_id": "read", "name": "fs_read"})
    turn.finish_step({"call_id": "read", "success": True})
    assert turn.freeze_reply("<think>Private detail") == ""
    turn.finish("cancelled", {})
    assert frames[-1]["event"]["type"] == "turn.stopped"
    assert frames[-1]["event"]["finishedBeforeStop"] == "Read a file before I stopped."
    assert "Private" not in repr(frames)


def test_wrapped_reply_keeps_the_failure_after_the_answer():
    frames = []
    turn = OwlTurnStream(("first", "juniper"), frames.append, guarded=True)
    task = "Το μήνυμα δεν στάλθηκε."
    notice = "I couldn't verify every link."
    turn.answer_chunk(
        f"<think>Private detail</think>\n{task}\n<follow_ups>\n- More?\n</follow_ups>\n\n{notice}"
    )
    turn.finish("completed", {})
    assert frames[-1]["event"]["summary"] == f"{task}\n\n{notice}"


def test_background_progress_counts_only_visible_steps(tmp_path, monkeypatch):
    seen = []
    activity = OwlActivity(None)
    monkeypatch.setattr(activity, "worker_event", lambda w, kind, **data: seen.append(data))
    worker = Worker("job-1", "owl", "parent", "Compare prices", state="running")
    updates = SessionUpdates(tmp_path, deferred_answers=True)
    for name in ("tool_search", "web_search"):
        for update in updates.updates("tool_call_started", {"name": name, "call_id": name}):
            activity.update(worker, update, tool_name=name)
    assert worker.step_codes == ["web_search"] and len(seen) == 1


def test_background_labels_never_echo_private_task_context():
    brief = "```owl-source Conversation context\nPrivate detail\n```"
    worker = Worker("job-1", "owl", "parent", brief, summary='{"owlHostAction": "owlCreated"}')
    public = worker.public()
    assert worker.brief == brief
    assert public["brief"] and "Private detail" not in repr(public)
    assert public["summary"] == ""


@pytest.mark.parametrize("private", ["new.opaque.call", "mcp__test__arbitrary"])
def test_worker_result_protects_the_current_call_metadata(host_for, private):
    def turn(session, message, token):
        if "start_owl_worker" in session.tools:
            return _delegate(session, "Revisa las notas.")
        surface = session.surface
        surface.emit_tool_call_started("new.opaque.call", "mcp__test__arbitrary", "{}")
        surface.emit_tool_call_completed("new.opaque.call", True, "ok")
        surface.emit_message_end('{"dato": "' + private + '"}')
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    host.call("session/prompt", _owl_prompt(sid, "check", "Revisa las notas."))
    final = host.out.wait_for(
        lambda m: (
            m.get("params", {}).get("update", {}).get("kind") in {"worker.done", "worker.failed"}
        )
    )["params"]["update"]
    assert final["kind"] == "worker.failed"
    assert private not in repr(host.updates(sid))
