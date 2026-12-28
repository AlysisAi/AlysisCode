"""Model-facing continuity across two ACP server lifetimes, using isolated state and fake models."""

from __future__ import annotations

import json
import socket
import sys
from contextlib import closing, contextmanager
from copy import deepcopy

import pytest

from alysis_code import logging_redaction
from alysis_code.cli_impl.chat.loop import _clear_chat_conversation
from alysis_code.compaction.conversation_compactor import MEMORY_MARKER, PINS_MARKER
from alysis_code.ide import protocol, stdio_bridge
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from tests.test_ide_stdio_bridge import _wait_for_job_workers

workspace = _workspace_fixture

PIN = "Keep the blue cover on the logbook."
DECISION = "Use a stitched binding."
TAIL = "The next chapter is about maps."
ANSWER = "The map chapter is ready."
NEXT = "Continue the map chapter."


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    attempts = []

    def local_only(original):
        def connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                # Windows implements the event loop's wake-up pipe with a stdlib
                # socket pair. Keep every other network call, even loopback, blocked.
                if sys.platform == "win32" and address[0] in ("127.0.0.1", "::1"):
                    pair = getattr(socket, "_fallback_socketpair", None)
                    if sys._getframe(1).f_code is getattr(pair, "__code__", None):
                        return original(sock, address)
                attempts.append(sock.family)
                raise AssertionError("Unexpected network access during an offline ACP turn")
            return original(sock, address)

        return connect

    for method in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, method, local_only(getattr(socket.socket, method)))
    yield
    assert not attempts


def _request_for(model, prompt):
    for request in model.requests:
        if any(m.get("role") == "user" and m.get("content") == prompt for m in request):
            return request
    pytest.fail("The fake model did not receive the requested turn")


def _memory(request, marker):
    (data,) = [
        message["content"].split("\n", 1)[1]
        for message in request
        if message.get("role") == "user" and str(message.get("content")).startswith(marker + "\n")
    ]
    return json.loads(data)


@contextmanager
def _compacted_owl(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, _Model(ANSWER))) as first:
        session_id = first.call("session/new", first.setup("Edit the logbook."))["sessionId"]
        first.ask(session_id, PIN)
        bridge = first.agent._bridge
        _wait_for_job_workers(bridge, timeout=5)
        session = bridge._sessions[session_id].agent_session
        _append_turns(session, count=14, prefix="notebook")
        compactor = session.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([_summary(decisions=[DECISION])])
        compacted, changed = compactor.compact_now(
            messages=session.messages, tool_list=session.tool_list, main_model="test-model"
        )
        assert changed and DECISION in _memory(compacted, MEMORY_MARKER)["decisions"]
        assert PIN in [p["text"] for p in _memory(compacted, PINS_MARKER)["pins"]]
        session.messages[:] = compacted
        yield first, session_id, session


def _post_load(workspace, monkeypatch, session_id):
    model = _Model("Continuing.")
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        setup = second.setup("Edit the logbook.")
        setup["_meta"]["alysis"]["replay"] = False
        second.call("session/load", {**setup, "sessionId": session_id})
        assert second.ask(session_id, NEXT)["stopReason"] == "end_turn"
    return _request_for(model, NEXT)


def _user_text(request):
    return [m["content"] for m in request if m.get("role") == "user"]


def test_committed_revision_wins_over_older_working_copy(workspace, monkeypatch):
    latest = "Use a spiral binding."
    with _compacted_owl(workspace, monkeypatch) as (first, session_id, session):
        # Commit a later projection while the compactor files still hold the previous revision.
        events = session.store.events_snapshot()
        payload = deepcopy(
            next(
                e["payload"]
                for e in reversed(events)
                if e["type"] == "conversation_summary_updated"
            )
        )
        projected = payload["active_conversation_messages"]
        (head,) = [m for m in projected if m["content"].startswith(MEMORY_MARKER + "\n")]
        summary = _memory(projected, MEMORY_MARKER)
        summary["decisions"] = [latest]
        head["content"] = MEMORY_MARKER + "\n" + json.dumps(summary)
        session.store.append("conversation_summary_updated", payload)
        first.ask(session_id, TAIL)
        _wait_for_job_workers(first.agent._bridge, timeout=5)

    request = _post_load(workspace, monkeypatch, session_id)
    assert TAIL in _user_text(request)
    decisions = _memory(request, MEMORY_MARKER)["decisions"]
    assert decisions == [latest]


def test_storage_only_metadata_stays_out_of_the_model_request(workspace, monkeypatch):
    # Opaque metadata belongs to the storage envelope. The ordinary model-visible
    # decision and pin are controls, so dropping all memory cannot satisfy the test.
    markers = ("catalog drawer lavender", "catalog drawer apricot")
    with _compacted_owl(workspace, monkeypatch) as (_, session_id, session):
        paths = (
            session.conversation_compactor.summary_path,
            session.conversation_compactor.pins_path,
        )
    for path, marker in zip(paths, markers, strict=True):
        document = json.loads(path.read_text(encoding="utf-8"))
        document["storage_fixture_label"] = marker
        path.write_text(json.dumps(document), encoding="utf-8")
    request = _post_load(workspace, monkeypatch, session_id)
    assert DECISION in _memory(request, MEMORY_MARKER)["decisions"]
    assert PIN in [p["text"] for p in _memory(request, PINS_MARKER)["pins"]]
    assert all(marker not in json.dumps(request) for marker in markers)


def _resume_field(messages, field):
    if field == "decision":
        return _memory(messages, MEMORY_MARKER)["decisions"]
    return [p["text"] for p in _memory(messages, PINS_MARKER)["pins"]]


@pytest.mark.parametrize(
    ("field", "fixture_text", "marker"),
    [("decision", DECISION, "stitched binding"), ("pin", PIN, "blue cover")],
    ids=["summary-decision", "pin-text"],
)
def test_load_sanitizes_model_visible_memory(workspace, monkeypatch, field, fixture_text, marker):
    # Both fixtures are ordinary logbook sentences. Install a synthetic policy only
    # after the first server stops, so a write-time transformation cannot pass.
    with _compacted_owl(workspace, monkeypatch) as (_, session_id, _session):
        pass

    model = _Model("Continuing.")
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        with monkeypatch.context() as policy:
            shared_redact = getattr(logging_redaction, "redact_secret_text", None)
            if shared_redact is None:
                # Release predates the shared text-field redactor.
                policy.setattr(protocol, "_env_secret_values", lambda: (marker,))
                expected = protocol.redact_secrets(fixture_text)
            else:

                def redact_fixture_text(text):
                    return shared_redact(text).replace(marker, "<redacted>")

                policy.setattr(logging_redaction, "redact_secret_text", redact_fixture_text)
                expected = logging_redaction.redact_secret_text(fixture_text)
            assert expected == fixture_text.replace(marker, "<redacted>")
            setup = second.setup("Edit the logbook.")
            setup["_meta"]["alysis"]["replay"] = False
            second.call("session/load", {**setup, "sessionId": session_id})

        # Verify the load boundary before sending the next prompt.
        restored = second.agent._bridge._sessions[session_id].agent_session.messages
        values = _resume_field(restored, field)
        assert expected in values and fixture_text not in values
        assert second.ask(session_id, NEXT)["stopReason"] == "end_turn"

    request = _request_for(model, NEXT)
    assert expected in _resume_field(request, field)
    assert marker not in json.dumps(request)
    # Retaining the unaffected memory field rules out dropping both memory blocks.
    if field == "decision":
        assert PIN in _resume_field(request, "pin")
    else:
        assert DECISION in _resume_field(request, "decision")


def test_clear_drops_the_previous_generation(workspace, monkeypatch):
    with _compacted_owl(workspace, monkeypatch) as (first, session_id, session):
        _clear_chat_conversation(session=session, pending_images=[])
        first.ask(session_id, TAIL)
        _wait_for_job_workers(first.agent._bridge, timeout=5)
    request = _post_load(workspace, monkeypatch, session_id)
    assert TAIL in _user_text(request)
    assert PIN not in json.dumps(request) and DECISION not in json.dumps(request)
    assert not any(t.startswith((PINS_MARKER, MEMORY_MARKER)) for t in _user_text(request))


def test_disabled_compactor_resumes_the_plain_conversation(workspace, monkeypatch):
    create = stdio_bridge.create_session
    created = []

    def without_compaction(**kwargs):
        kwargs.update(
            enable_compaction=False,
            enable_tool_output_offload=False,
            enable_conversation_summarization=False,
        )
        session = create(**kwargs)
        created.append(session)
        return session

    monkeypatch.setattr(stdio_bridge, "create_session", without_compaction)
    with closing(_Engine(workspace, monkeypatch, _Model(ANSWER))) as first:
        session_id = first.call("session/new", first.setup("Edit the logbook."))["sessionId"]
        first.ask(session_id, TAIL)
        _wait_for_job_workers(first.agent._bridge, timeout=5)
    request = _post_load(workspace, monkeypatch, session_id)
    assert len(created) == 2 and all(s.conversation_compactor is None for s in created)
    turns = [(m["role"], m.get("content")) for m in request]
    assert turns[turns.index(("user", TAIL)) + 1] == ("assistant", ANSWER)
    assert not any(t.startswith((PINS_MARKER, MEMORY_MARKER)) for t in _user_text(request))


def test_content_already_in_the_tail_occurs_once(workspace, monkeypatch):
    with _compacted_owl(workspace, monkeypatch) as (first, session_id, _):
        first.ask(session_id, PIN)
        _wait_for_job_workers(first.agent._bridge, timeout=5)
    request = _post_load(workspace, monkeypatch, session_id)
    assert PIN in _user_text(request)
    text = _user_text(request)
    count = sum(line.count(PIN) for line in text)
    assert count == 1


def test_newer_correction_follows_the_memory_head(workspace, monkeypatch):
    correction = "Correction: use a spiral binding."
    with _compacted_owl(workspace, monkeypatch) as (first, session_id, _):
        first.ask(session_id, correction)
        _wait_for_job_workers(first.agent._bridge, timeout=5)
    request = _post_load(workspace, monkeypatch, session_id)
    assert DECISION in _memory(request, MEMORY_MARKER)["decisions"]
    text = _user_text(request)
    (head_index,) = [i for i, line in enumerate(text) if line.startswith(MEMORY_MARKER + "\n")]
    assert text.count(correction) == 1
    assert head_index < text.index(correction) < text.index(NEXT)


def test_owl_profile_and_scoped_context_reach_the_model_once_after_resume(workspace, monkeypatch):
    class Captured(_Model):
        def __init__(self, answer):
            super().__init__(answer)
            self.offered = []

        def tools_for(self, prompt):
            return self.offered[self.requests.index(_request_for(self, prompt))]

        def chat(self, *, messages, **kwargs):
            self.offered.append(
                [
                    tool["function"]["name"]
                    for tool in kwargs.get("tools") or []
                    if "function" in tool
                ]
            )
            return super().chat(messages=messages, **kwargs)

    note = "Violet's delivery is Tuesday."
    previous = "Speak with the precision of a mapmaker."
    updated = "Explain in short numbered paragraphs."

    def open_owl(host, personality, existing=None):
        setup = host.setup("Obsolete instructions.")
        setup["_meta"]["alysis"].update(
            {
                "owlId": "juniper",
                "managedBrowser": False,
                "owlTurnEvents": True,
                "owlProfile": {
                    "owlId": "juniper",
                    "name": "Juniper",
                    "personality": personality,
                    "personalityVersion": 1,
                },
            }
        )
        if existing:
            setup["_meta"]["alysis"]["replay"] = False
            setup["sessionId"] = existing
            host.call("session/load", setup)
            return existing
        return host.call("session/new", setup)["sessionId"]

    def ask(host, sid, text, turn):
        host.call(
            "session/prompt",
            {
                "sessionId": sid,
                "prompt": [
                    {
                        "type": "text",
                        "text": json.dumps({"threadNotes": note}),
                        "annotations": {"audience": ["assistant"]},
                    },
                    {"type": "text", "text": text},
                ],
                "_meta": {"alysis": {"owlTurn": {"v": 1, "turnId": turn, "owlId": "juniper"}}},
            },
        )
        _wait_for_job_workers(host.agent._bridge, timeout=5)

    first_model = Captured(ANSWER)
    with closing(_Engine(workspace, monkeypatch, first_model)) as first:
        sid = open_owl(first, previous)
        ask(first, sid, TAIL, "first")
        request = json.dumps(_request_for(first_model, TAIL), ensure_ascii=False)
        assert request.count(note) == 1 and request.count(previous) == 1
        assert "Obsolete instructions." not in request
        main_tools = first_model.tools_for(TAIL)
        assert main_tools.count("start_owl_worker") == 1
        assert main_tools.count("cancel_owl_worker") == 1
        session = first.agent._bridge._sessions[sid].agent_session
        _append_turns(session, count=14, prefix="notebook")
        compactor = session.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([_summary(decisions=[DECISION])])
        compacted, changed = compactor.compact_now(
            messages=session.messages, tool_list=session.tool_list, main_model="test-model"
        )
        assert changed
        session.messages[:] = compacted

    model = Captured("Continuing.")
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        open_owl(second, updated, sid)
        ask(second, sid, NEXT, "second")
        request = json.dumps(_request_for(model, NEXT), ensure_ascii=False)
        assert request.count(note) == 1 and request.count(updated) == 1
        assert previous not in request
        resumed_tools = model.tools_for(NEXT)
        assert resumed_tools.count("start_owl_worker") == 1
        assert DECISION in request


def test_owl_offers_only_permitted_tools_after_mode_switch(workspace, monkeypatch):
    offered = []

    class Capture(_Model):
        def chat(self, *, messages, **kwargs):
            offered.append(
                {tool["function"]["name"] for tool in kwargs["tools"] if "function" in tool}
            )
            return super().chat(messages=messages, **kwargs)

    with closing(_Engine(workspace, monkeypatch, Capture("Understood."))) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True,
            owlProfile={"owlId": "juniper", "name": "Juniper"},
        )
        sid = host.call("session/new", setup)["sessionId"]
        # A list stays within reach after the message that brought it.
        cases = [
            ("read_only", False, False),
            ("read_only", True, True),
            ("default", False, True),
            ("read_only", False, True),
        ]
        for turn, (mode, attached, lists) in enumerate(cases):
            host.call("session/set_mode", {"sessionId": sid, "modeId": mode})
            prompt = _owl_prompt(sid, str(turn), "¿Qué opciones hay?")
            if attached:
                prompt["_meta"]["alysis"]["owlFiles"] = [{"name": "enero.csv", "text": "a,b\n1,2"}]
            host.call("session/prompt", prompt)
            _wait_for_job_workers(host.agent._bridge, timeout=5)
            assert len(offered) == turn + 1
            assert "start_owl_worker" in offered[-1]
            for name in ("read_owl_csv", "group_owl_csv"):
                assert (name in offered[-1]) == lists
            assert ("make_owl_file" in offered[-1]) == (mode == "default")


@pytest.mark.parametrize("case", ["accepted", "rejected", "partial", "mixed", "empty", "overlong"])
def test_only_a_complete_accepted_handoff_finishes_the_main_turn(workspace, monkeypatch, case):
    from alysis_code.llm.types import LLMResponse, ToolCall

    ack = "Θα λάβεις την αναφορά εδώ."
    follow_up = "Χρειάζομαι περισσότερες πληροφορίες."
    report = "Οι δύο προσφορές είναι ισοδύναμες."
    foreground = []

    class Delegate(_Model):
        def chat(self, *, messages, **kwargs):
            names = {t["function"]["name"] for t in kwargs["tools"] if "function" in t}
            if "start_owl_worker" not in names:
                return super().chat(messages=messages, **kwargs)
            foreground.append(deepcopy(messages))
            if len(foreground) > 1:
                return LLMResponse(content=follow_up, tool_calls=[], raw={})
            args = {"brief": "" if case == "rejected" else "Σύγκρινε δύο προσφορές των 50 €."}
            if case == "empty":
                args["handoff_reply"] = " "
            elif case == "overlong":
                args["handoff_reply"] = ack * 12
            elif case != "partial":
                args["handoff_reply"] = ack
            calls = [ToolCall("assignment", "start_owl_worker", args)]
            if case == "mixed":
                calls.append(ToolCall("other", "cancel_owl_worker", {"task": "missing"}))
            return LLMResponse(content="", tool_calls=calls, raw={})

    with closing(_Engine(workspace, monkeypatch, Delegate(report))) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True,
            owlProfile={"owlId": "juniper", "name": "Juniper"},
        )
        sid = host.call("session/new", setup)["sessionId"]
        prompt = _owl_prompt(sid, "compare", "Σύγκρινε τις προσφορές στο παρασκήνιο.")
        assert host.call("session/prompt", prompt)["stopReason"] == "end_turn"
        if case != "rejected":
            done = host.out.wait_for(
                lambda m: m.get("params", {}).get("update", {}).get("kind") == "worker.done"
            )
            assert done["params"]["update"]["text"] == report
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        answers = [e["text"] for e in _owl_events(host, sid) if e["type"] == "message.delta"]
        assert len(foreground) == (1 if case == "accepted" else 2)
        if case == "accepted":
            assert "".join(answers) == ack
            history = host.agent._bridge._sessions[sid].agent_session.messages
            assert (
                sum(m.get("role") == "assistant" and m.get("content") == ack for m in history) == 1
            )
            assert sum(bool(m.get("tool_calls")) for m in history) == 1
        else:
            assert ack not in "".join(answers)
            assert any(m["role"] == "tool" for m in foreground[-1])


def test_owned_owl_retention_follows_the_real_cut_and_load(workspace, monkeypatch):
    def setup(server):
        request = server.setup("")
        request["_meta"]["alysis"].update(
            owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juniper"}, replay=False
        )
        return request

    def ask(server, number, text):
        prompt = _owl_prompt(sid, f"reply-id-{number}", text)
        prompt["_meta"]["alysis"]["owlSource"] = {"id": f"opaque-id-{number}"}
        server.call("session/prompt", prompt)
        _wait_for_job_workers(server.agent._bridge, timeout=5)

    model = _Model("Received")
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid = first.call("session/new", setup(first))["sessionId"]
        session = first.agent._bridge._sessions[sid].agent_session
        comp = session.conversation_compactor
        comp.compactor_client = _FakeCompactorClient(
            [_summary(decisions=["Compare alternatives."])]
        )
        for number in range(1, 39):
            model.reply = "Comparative notes. " * 30 if number <= 30 else "Noted."
            if number == 3:
                model.reply = "Juniper handling fee 91 EUR."
            ask(
                first,
                number,
                "Marigold second option 37 EUR." if number == 31 else f"Review {number}.",
            )
        folded, changed = comp.compact_now(
            messages=session.messages, tool_list=session.tool_list, main_model="test-model"
        )
        assert changed
        session.messages[:] = folded
        first.agent._report_context(first.agent._sessions[sid], turn_ended=True)
        marks = [
            u["_meta"]["alysis"]
            for u in first.updates(sid)
            if u["sessionUpdate"] == "usage_update"
            and u.get("_meta", {}).get("alysis", {}).get("compacted")
        ]
        assert len(marks) == 1
        kept = marks[0]["owlRetention"]
        assert kept["through"] == "opaque-id-38"
        assert kept["revision"] == 1
        survivors = [
            i
            for i in range(1, 39)
            if any(
                row.get("content")
                == ("Marigold second option 37 EUR." if i == 31 else f"Review {i}.")
                for row in folded
            )
        ]
        assert len(survivors) > 6 and 31 in survivors and 3 not in survivors
        # A complete request is still in context when only its excerpt survived.
        # Its reply may already be gone and must remain separately retrievable.
        head = next(
            row["content"] for row in folded if str(row.get("content")).startswith(PINS_MARKER)
        )
        pins = json.loads(head.split("\n", 1)[1])["pins"]
        excerpts = {pin["text"] for pin in pins if not pin["source"].get("truncated")}
        pinned = [i for i in range(1, 39) if f"Review {i}." in excerpts]
        assert pinned and not set(pinned).intersection(survivors)
        assert 3 not in pinned and "opaque-id-" not in head
        assert kept["ids"] == [f"opaque-id-{i}" for i in [*pinned, *survivors]]
        assert kept["replies"] == [f"reply-id-{i}" for i in survivors]
        assert "opaque-id-" not in str(comp.compactor_client.captured_payloads)
        assert comp.compactor_client.calls == 1

    with closing(_Engine(workspace, monkeypatch, model)) as second:
        result = second.call("session/load", dict(setup(second), sessionId=sid))
        assert result["_meta"]["alysis"]["owlRetention"] == kept
        ask(second, 39, "Use the second option and show the total for Marigold.")
        assert str(model.requests[-1]).count("37 EUR") == 1
        assert "91 EUR" not in str(model.requests[-1])
        for private in ("opaque-id-", "reply-id-", "_owl_source"):
            assert private not in str(model.requests)


def test_owl_retention_split_exchange_replay_and_clear():
    from alysis_code.acp.owl_turn import owl_source_ids
    from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages
    from alysis_code.compaction.owl_history import retained_history

    assert owl_source_ids({"alysis": {}}, "t") == (None, [])
    assert owl_source_ids({"alysis": {"owlSource": {"id": "bad id"}}}, "t") == (None, [])
    assert retained_history([{"role": "user"}], [], 1) is None
    prefix = {"role": "user", "content": "history", "_owl_source": {"history": ["p1", "p2"]}}
    user = {"role": "user", "content": "same", "_owl_source": {"id": "u1", "turn": "t1"}}
    answer = {"role": "assistant", "content": "answer"}
    last = {"role": "user", "content": "same", "_owl_source": {"id": "u2", "turn": "t2"}}
    active = [prefix, answer, last]
    kept = retained_history([prefix, user, answer, last], active, 2)
    assert kept == {"revision": 2, "through": "u2", "ids": ["p1", "p2", "u2"], "replies": ["t1"]}
    assert retained_history(active, [answer, last], 3) == {**kept, "revision": 3, "ids": ["u2"]}
    receipt = {}
    events = [
        {
            "type": "conversation_summary_updated",
            "payload": {
                "active_conversation_messages": active,
                "owl_retention": kept,
            },
        },
        {"type": "conversation_cleared", "payload": {}},
    ]
    assert _load_chat_resume_messages(None, event_records=events, owl_retention=receipt) == []
    assert receipt == {}
