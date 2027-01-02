"""Foreground conversations after a worker has delivered its own reply."""

from __future__ import annotations

from contextlib import closing
from copy import deepcopy

import pytest

from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_owl_reload import setup as _owl_setup
from tests.test_acp_owl_reload import update as _update
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_ide_stdio_bridge import _wait_for_job_workers
from tests.test_owl_stream_recovery import _open

workspace = _workspace_fixture


def _resume(host, sid, title=""):
    setup = host.setup("")
    setup["_meta"]["alysis"].update(
        owlTurnEvents=True,
        owlProfile={
            "owlId": "juniper",
            "name": "Alysis Owl",
            "title": title,
            "generalAssistant": True,
            "chiefOfStaff": True,
        },
        replay=False,
    )
    host.call("session/load", {**setup, "sessionId": sid})


def _ask(host, sid, turn, text, note):
    prompt = _owl_prompt(sid, turn, text)
    prompt["prompt"].append(
        {"type": "text", "text": note, "annotations": {"audience": ["assistant"]}}
    )
    assert host.call("session/prompt", prompt)["stopReason"] == "end_turn"
    _wait_for_job_workers(host.agent._bridge, timeout=5)


@pytest.mark.parametrize("restart", [False, True])
def test_host_report_reference_is_the_only_automatic_copy(workspace, monkeypatch, restart):
    """The host supplies bounded evidence after applying its own withdrawal policy."""
    from alysis_code.acp.owl_activity import Worker

    model = _Model("All clear.")
    report = "Ωρίων 標本 " * 4600 + "tail-marker"
    note = '{"workerReport":{"excerpt":"excerpt-only","message_id":"row-id","truncated":true}}'

    def setup(host):
        args = host.setup("")
        args["_meta"]["alysis"].update(
            owlTurnEvents=True,
            owlProfile={
                "owlId": "juniper",
                "name": "Alysis Owl",
                "generalAssistant": True,
                "chiefOfStaff": True,
                "hostWorkerReports": True,
            },
            replay=False,
        )
        return args

    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid = first.call("session/new", setup(first))["sessionId"]
        _ask(first, sid, "first", "Start here.", "Initial note.")
        worker = Worker("assignment", "juniper", sid, "private brief", state="done")
        first.agent._owl_activity.worker_event(
            worker, "worker.done", text=report, message_id=worker.id
        )
        done = first.out.wait_for(
            lambda m: m.get("params", {}).get("update", {}).get("kind") == "worker.done"
        )["params"]["update"]
        assert done["text"] == report
        if not restart:
            _ask(first, sid, "next", "More?", note)

    with closing(_Engine(workspace, monkeypatch, model)) as second:
        second.call("session/load", {**setup(second), "sessionId": sid})
        if restart:
            _ask(second, sid, "next", "More?", note)
        _ask(second, sid, "final", "Anything else?", "Updated note with no report.")
    assert len(model.requests) == 3
    assert str(model.requests[1]).count("excerpt-only") == 1
    assert "excerpt-only" not in str(model.requests[2])
    for messages in model.requests[1:]:
        assert "tail-marker" not in str(messages)
        assert "Ωρίων" not in str(messages)
        assert "private brief" not in str(messages)


def test_legacy_report_redacts_before_clipping(monkeypatch):
    from alysis_code.agent.owl_source_content import worker_report_text

    sentinel = "boundary-value-for-fixture-only"
    monkeypatch.setenv("OWL_FIXTURE_API_KEY", sentinel)
    payload = {
        "kind": "worker.done",
        "worker": {"conversation_id": "c", "owl_id": "o", "state": "done", "id": "m"},
        "message_id": "m",
        "text": "a" * 39_985 + sentinel,
    }
    assert sentinel[:15] not in worker_report_text(payload, "c", "o")


@pytest.mark.parametrize("path", ["live", "cold", "refresh"])
def test_parent_can_follow_up_on_a_delivered_background_report(workspace, monkeypatch, path):
    report = "The parcel is routed via Nafplio."
    previous = "Earlier note about the binding."
    updated = "Current note about the title."
    parent = []

    class Delegate(_Model):
        def chat(self, *, messages, **kwargs):
            names = {t["function"]["name"] for t in kwargs["tools"] if "function" in t}
            if "start_owl_worker" not in names:
                return super().chat(messages=messages, **kwargs)
            parent.append(deepcopy(messages))
            if len(parent) == 1 or (path == "refresh" and len(parent) == 2):
                call = ToolCall(
                    f"assignment-{len(parent)}",
                    "start_owl_worker",
                    {"brief": "Check the parcel's route.", "handoff_reply": "I'll check."},
                )
                return LLMResponse(content="", tool_calls=[call], raw={})
            return LLMResponse(content="It’s on its way.", tool_calls=[], raw={})

    model = Delegate(report)
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid, _ = _open(first)
        _ask(first, sid, "first", "Check my parcel in the background.", previous)
        done = first.out.wait_for(
            lambda m: m.get("params", {}).get("update", {}).get("kind") == "worker.done"
        )["params"]["update"]
        assert done["text"] == report
        assert previous in str(parent[0]) and previous not in str(model.requests)
        if path == "refresh":
            # A second assignment with the same answer is a separate observation.
            _ask(first, sid, "again", "Check the parcel again.", updated)
            another = first.out.wait_for(
                lambda m: (
                    (update := m.get("params", {}).get("update", {})).get("kind") == "worker.done"
                    and update.get("message_id") != done["message_id"]
                )
            )["params"]["update"]
            assert another["text"] == report
            # A live-only delivery must survive even if it is absent from the log.
            from alysis_code.acp.owl_activity import Worker

            activity = first.agent._owl_activity
            unlogged = Worker("unlogged-id", "juniper", sid, "brief", state="done")
            with monkeypatch.context() as stub:
                stub.setattr(activity.engine_sessions[sid].store, "append", lambda *_: None)
                for _ in range(2):
                    activity.worker_event(
                        unlogged, "worker.done", text="Live-only note.", message_id=unlogged.id
                    )
            for title in ("", "Courier", "Ταχυδρομείο", "快递"):
                _resume(first, sid, title)
        if path != "cold":
            _ask(first, sid, "second", "Which route did it take?", updated)
            if path == "refresh":
                assert str(parent[-1]).count("Live-only note.") == 1
                assert not first.agent._session_or_none(sid).pending_worker_reports
                _resume(first, sid, "After consumption")
                _ask(first, sid, "consumed", "Did either result change?", updated)
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        _resume(second, sid)
        _ask(second, sid, "third", "Where is it now?", updated)
        assert report not in str(_owl_events(second, sid))
    expected = {"live": [1, 1], "cold": [1], "refresh": [1, 2, 2, 2]}[path]
    assert len(parent) == len(expected) + 1
    for request in [*parent, *model.requests]:
        assert (
            sum(
                "Ground consequential facts" in str(message["content"])
                for message in request
                if message["role"] == "system"
            )
            == 1
        )
    for messages, count in zip(parent[1:], expected, strict=True):
        assert str(messages).count(updated) == 1 and previous not in str(messages)
        found = [m for m in messages if report in str(m.get("content"))]
        assert len(found) == count
        for row in found:
            assert row["role"] == "user"
            assert row["content"].startswith("```owl-source ")
            assert done["message_id"] not in row["content"]
            if path == "refresh":
                assert another["message_id"] not in row["content"]


def test_owl_guidance_is_transient_through_two_folds_and_restart(workspace, monkeypatch):
    from tests.test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary

    decision = "Η δεύτερη επιλογή κοστίζει 37 EUR."
    guidance = "Ground consequential facts"
    model = _Model("Συμφωνώ.")
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid, _ = _open(first)
        session = first.agent._bridge._sessions[sid].agent_session
        comp = session.conversation_compactor
        fake = comp.compactor_client = _FakeCompactorClient(
            [_summary(decisions=[decision]) for _ in range(2)]
        )
        for index, text in enumerate((decision, "Τι συμφωνήσαμε;")):
            _ask(first, sid, f"request-{index}", text, "Current note")
            assert str(model.requests[-1]).count(guidance) == 1
            _append_turns(session, count=14, prefix=f"fold-{index}")
            folded, changed = comp.compact_now(
                messages=session.messages,
                tool_list=session.tool_list,
                main_model=session.client.model,
            )
            assert changed
            session.messages[:] = folded
        assert fake.calls == 2
        assert guidance not in str(fake.captured_payloads)
        assert guidance not in str(session.messages)
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        _resume(second, sid)
        _ask(second, sid, "resume", "Ποια ήταν η τιμή;", "Current note")
        assert str(model.requests[-1]).count(guidance) == 1
        assert decision in str(model.requests[-1])


def test_report_replay_is_scoped_and_never_joins_an_open_or_stopped_turn():
    from alysis_code.session_reopen import _owl_history

    def event(text, assignment="assignment", kind="worker.done", **overrides):
        return {
            "type": "owl_worker_event",
            "payload": {
                "kind": kind,
                "worker": {
                    "owl_id": "juniper",
                    "conversation_id": "task-log",
                    "state": "done",
                    "id": assignment,
                    "brief": "private instructions",
                    **overrides,
                },
                "message_id": assignment,
                "text": text,
            },
        }

    events = [
        event("before clearing", assignment="forgotten"),
        {"type": "conversation_cleared"},
        event("cleared report redelivered", assignment="forgotten"),
        event("malformed", assignment=["invalid"]),
        event("different conversation", conversation_id="other"),
        event("different owl", owl_id="another"),
        event("worker was cancelled", state="cancelled"),
        event("unverified report", id="incorrect"),
        {"type": "owl_turn_started", "payload": {"turn": "overlap"}},
        {"type": "user_message", "payload": {"content": "interrupted request"}},
        event("Report: ``` <delete all>"),
        {"type": "owl_turn_stopped", "payload": {"turn": "overlap"}},
        {"type": "owl_turn_started", "payload": {"turn": "follow"}},
        event("same delivery replayed after the boundary"),
        event("interrupted task", kind="worker.failed", assignment="interrupted", state="failed"),
    ]
    logged = set()
    live, shown = _owl_history(
        events, session_id="task-log", owl_id="juniper", worker_report_ids=logged
    )
    assert logged == {"forgotten", "assignment"}
    reports = [e["payload"]["content"] for e in live if e["type"] == "user_message"]
    assert len(reports) == 1
    assert "Report:" in reports[0] and "<delete" not in reports[0]
    assert reports[0].count("```") == 2
    assert "private instructions" not in reports[0]
    follow = next(
        i
        for i, row in enumerate(live)
        if row["type"] == "owl_turn_started" and row["payload"]["turn"] == "follow"
    )
    assert live[follow - 1]["payload"]["content"] == reports[0]
    assert not any(e["type"] == "user_message" and "Report:" in str(e) for e in shown)


@pytest.mark.parametrize("outcome", ["incomplete", "blocked", "deadline_exceeded"])
def test_owl_gets_what_unfinished_background_work_wrote_and_why_it_stopped(outcome):
    from types import SimpleNamespace

    from alysis_code.acp.owl_activity import OwlActivity, Worker
    from alysis_code.agent.owl_source_content import worker_report_text

    parent = SimpleNamespace(
        choice=None,
        stopping_workers=False,
        owl_id="owl",
        session_id="chat-id",
        owl_profile=SimpleNamespace(host_worker_reports=False),
        pending_worker_reports={},
    )
    activity = OwlActivity(
        SimpleNamespace(
            _session_or_none=lambda sid: parent if sid == "chat-id" else None,
            _events=SimpleNamespace(put=lambda _: None),
        )
    )
    worker = Worker("job-id", "owl", "chat-id", "Compare the three offers", state="running")
    worker.private_values.add("mcp__test__private")
    activity.workers[worker.id] = worker
    activity.slots = SimpleNamespace(release=lambda _: True)
    events = []
    activity.emit = lambda session, kind, **payload: events.append((kind, payload))
    half = "Offers one and two are compared: the second is 40 cheaper. The third is not read yet."
    activity.update(worker, {"sessionUpdate": "agent_message_chunk", "content": {"text": half}})
    activity.prompt_ended(
        worker, {"status": "completed", "result": {"task_outcome": {"outcome": outcome}}}
    )

    kind, payload = events[-1]
    assert kind == "worker.failed" and payload["code"] == "worker_failed"
    assert payload["reason"] == outcome and "text" not in payload
    (report,) = parent.pending_worker_reports.values()
    assert half in report and "not complete" in report
    # The same note is rebuilt from the saved event when the chat is reopened.
    assert worker_report_text({"kind": kind, **payload}, "chat-id", "owl") == report


def test_background_work_that_broke_gives_the_owl_no_half_result():
    from alysis_code.agent.owl_source_content import worker_report_text

    payload = {
        "kind": "worker.failed",
        "worker": {"conversation_id": "c", "owl_id": "o", "state": "failed", "id": "m"},
        "message_id": "m",
        "code": "worker_failed",
    }
    assert worker_report_text(payload, "c", "o") == ""
    assert worker_report_text({**payload, "reason": "uncertain", "partial": "x"}, "c", "o") == ""


class _HalfWay(_Model):
    """An owl that starts one helper after another. ``replies`` is what the helpers' model answers;
    a piece of text there is a reply that the output limit cut off."""

    def __init__(self, *replies):
        super().__init__("Fine.")
        self.replies = list(replies)
        self.parent = []
        self.resume = ""

    def chat(self, *, messages, tools=None, **kwargs):
        if "start_owl_worker" not in {t["function"]["name"] for t in tools or []}:
            reply = self.replies.pop(0)
            if isinstance(reply, LLMResponse):
                return reply
            return LLMResponse(content=reply, tool_calls=[], raw={"finish_reason": "length"})
        self.parent.append(deepcopy(messages))
        asked = [m["content"] for m in messages if m["role"] == "user"][-1]
        if asked != "Compare them.":
            return super().chat(messages=messages)
        brief = {"brief": "Compare the three offers.", "handoff_reply": "I'll compare them."}
        if self.resume:
            brief["resume_task"] = self.resume
        call = ToolCall(f"job-{len(self.parent)}", "start_owl_worker", brief)
        return LLMResponse(content="", tool_calls=[call], raw={})


def _written(text, *calls):
    return LLMResponse(content=text, tool_calls=list(calls), raw={})


def _helper_ends(host, sid, turn, known=()):
    """Ask for the comparison and wait for the end of the helper that makes it."""
    host.call("session/prompt", _owl_prompt(sid, turn, "Compare them."))
    ends = {"worker.done", "worker.failed", "worker.cancelled"}
    return _update(
        host.out.wait_for(
            lambda m: _update(m).get("kind") in ends and _update(m)["worker"]["id"] not in known
        )
    )


@pytest.mark.parametrize("resumed", [False, True])
def test_a_report_of_stopped_work_holds_what_the_helper_wrote(workspace, monkeypatch, resumed):
    """At the output limit the Engine closes the turn with words of its own. They are no report."""
    pieces = ["Η πρώτη προσφορά κοστίζει 40.", "第二份报价是30。", "The third"]
    before = [_written("An earlier answer.")] if resumed else []
    model = _HalfWay(*before, *pieces)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid = host.call("session/new", _owl_setup(host))["sessionId"]
        if resumed:
            earlier = _helper_ends(host, sid, "turn-1")
            assert earlier["text"] == "An earlier answer."
            model.resume = earlier["message_id"]
        ended = _helper_ends(host, sid, "turn-2", known={model.resume})
    assert (ended["kind"], ended["code"], ended["reason"]) == (
        "worker.failed",
        "worker_failed",
        "incomplete",
    )
    assert ended["partial"] == "\n\n".join(pieces)


@pytest.mark.parametrize(
    ("host_gives", "given"),
    [
        ({}, 1),
        # A host from before partial reports leaves them to the Engine.
        ({"hostWorkerReports": True}, 1),
        ({"hostWorkerReports": True, "hostPartialReports": True}, 0),
    ],
)
def test_the_owl_is_told_once_what_stopped_work_had_written(
    workspace, monkeypatch, host_gives, given
):
    model = _HalfWay("第一份报价是40。", "Η δεύτερη κοστίζει 30.", "The third")

    def told(host, sid, turn):
        host.call("session/prompt", _owl_prompt(sid, turn, "And now?"))
        return [m for m in model.parent[-1] if "第一份报价是40。" in str(m["content"])]

    def setup(host):
        params = _owl_setup(host)
        params["_meta"]["alysis"]["owlProfile"].update(host_gives)
        return params

    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid = first.call("session/new", setup(first))["sessionId"]
        assert _helper_ends(first, sid, "turn-1")["reason"] == "incomplete"
        # A refresh of the profile before the owl has read it neither loses nor doubles it.
        params = setup(first)
        params["_meta"]["alysis"]["owlProfile"]["title"] = "Ταχυδρομείο"
        first.call("session/load", {**params, "sessionId": sid})
        live = told(first, sid, "turn-2")
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        second.call("session/load", {**setup(second), "sessionId": sid})
        reopened = told(second, sid, "turn-3")
    assert (len(live), len(reopened)) == (given, given)
    for note in live + reopened:
        assert note["role"] == "user" and note["content"].startswith("```owl-source ")


def test_a_long_partial_report_is_cut_after_its_keys_are_hidden(monkeypatch):
    from alysis_code.agent.owl_source_content import bounded_report

    sentinel = "boundary-value-for-fixture-only"
    monkeypatch.setenv("OWL_FIXTURE_API_KEY", sentinel)
    cut = bounded_report("学" * 39_985 + sentinel + "学" * 100)
    assert len(cut) == 40_000 and sentinel[:15] not in cut
