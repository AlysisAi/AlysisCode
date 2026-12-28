"""One Owl ACP session with a scripted provider and an in-memory host."""

from __future__ import annotations

import json
import threading
import time
from contextlib import closing
from dataclasses import replace

import httpx
import pytest

from alysis_code.acp.owl_milestones import ModelWait
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.owl_team import ASSIGN, CREATE, LIST
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.turn.exploration import _owl_step_key
from alysis_code.llm.provider_limits import run_provider_limited_call
from alysis_code.llm.types import LLMError, LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_agent import owl_clock as _clock_fixture
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_team import BRIEF, PEER, _host_result, _tool
from tests.test_owls_failures import _turn_event_validator

workspace = _workspace_fixture
owl_clock = _clock_fixture
TRIGGER = "mcp__agents__trigger"
MEMORY = "mcp__agents__memory_update"
RECEIPTS = {
    MEMORY: {"kind": "memory", "text": "Ταξιδεύω με τρένο."},
    TRIGGER: {
        "kind": "schedule",
        "id": "everyday",
        "name": "Brief",
        "nextRun": "Daily at noon",
        "timeZone": "Europe/Athens",
    },
    CREATE: {"kind": "owlCreated", **PEER},
    ASSIGN: {"kind": "owlAssigned", "id": PEER["id"], "ids": [PEER["id"]]},
    LIST: {"kind": "owlList", "owls": [PEER]},
}
ARGS = {
    MEMORY: {"action": "append", "content": "Ταξιδεύω με τρένο."},
    TRIGGER: {"action": "create", "when": "schedule", "name": "Brief"},
    CREATE: {"name": PEER["name"], "role": "Έρευνα", "instructions": "Σύγκρινε διαδρομές."},
    ASSIGN: BRIEF,
    LIST: {},
}


def _open(host):
    setup = host.setup("")
    setup["_meta"]["alysis"].update(
        owlTurnEvents=True,
        owlProfile={
            "owlId": "juniper",
            "name": "Alysis Owl",
            "generalAssistant": True,
            "chiefOfStaff": True,
        },
    )
    sid = host.call("session/new", setup)["sessionId"]
    session = host.agent._bridge._sessions[sid].agent_session
    session.stream = True
    return sid, session


def _terminal(host, sid):
    events = _owl_events(host, sid)
    kinds = {"turn.done", "turn.failed", "turn.blocked", "turn.stopped"}
    assert [e for e in events if e["type"] in kinds] == [events[-1]]
    _turn_event_validator().validate(events[-1])
    return events[-1]


def _host_tool(operation, run):
    return ToolDef(
        operation,
        operation,
        {"type": "object"},
        run,
        {
            "tool_type": "mcp",
            "mcp_server_id": "agents",
            "host_mcp_tool": operation.split("__")[-1],
        },
    )


@pytest.mark.parametrize(
    ("replay", "operation"),
    [(replay, op) for replay in (False, True) for op in (CREATE, ASSIGN, LIST, TRIGGER, MEMORY)]
    + [("review", TRIGGER)],
)
def test_transport_drop_after_a_host_step(workspace, monkeypatch, operation, replay):
    seen, attempts, delays = [], [], []

    def run(args):
        seen.append(args)
        return _host_result(operation, RECEIPTS[operation])

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            def request():
                attempts.append(len(seen))
                n = len(attempts)
                if n == 1 or (replay and n == 3):
                    args = ARGS[operation]
                    if n == 3 and replay == "review":
                        args = {**args, "action": "review"}
                    tool = ToolCall(f"team-{n}", operation, args)
                    return LLMResponse(content="", tool_calls=[tool], raw={})
                if n == 2 or (not replay and n <= 4):
                    assert kwargs["stream"]
                    if n == 2:
                        kwargs["on_text_delta"]("Private fragment")
                    raise LLMError("Private diagnostic") from httpx.RemoteProtocolError(
                        "Server disconnected without sending complete message body"
                    )
                return _Model.chat(self, messages=messages, **kwargs)

            return run_provider_limited_call(
                call=request,
                operation="chat",
                provider_key="fixture",
                cancellation_token=kwargs["cancellation_token"],
                sleep_fn=delays.append,
                random_fn=lambda: 0.5,
            )

    model = Model("Εντάξει.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, session = _open(host)
        session.tools[operation] = _host_tool(operation, run)
        prompt = _owl_prompt(sid, "team", "Συνέχισε τη δουλειά με την ομάδα.")
        prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        result = host.answer(host.request("session/prompt", prompt))
        terminal = _terminal(host, sid)
        assert len(attempts) == 4, (attempts, result, terminal)
        assert delays == ([2.0] if replay else [2.0, 4.0])
        assert "Private" not in repr((_owl_events(host, sid), result))
        host.call("session/prompt", _owl_prompt(sid, "again", "Γεια σου!"))
        assert _owl_events(host, sid)[-1]["type"] == "turn.done"
        assert seen == [ARGS[operation]] * (2 if replay and operation == LIST else 1)
        if operation == TRIGGER:
            assert "result" in result and terminal["outcome"] == "scheduled"
        elif replay:
            assert "result" in result and terminal["type"] == "turn.done"
        elif operation == LIST:
            assert terminal["retryable"] and terminal["next"]["action"] == "retry"
        else:
            assert terminal["type"] == "turn.blocked"
            assert terminal["unblock"]["action"] == "review"
            assert terminal["copy"]["body"] == {"key": "body.stepsFinished", "params": {"count": 1}}
            assert "try again" not in result["error"]["message"].lower()


def test_review_and_create_are_aliases_only_for_the_mounted_schedule_tool():
    metadata = _host_tool(TRIGGER, lambda args: {}).metadata
    for when, marker, same in [
        ("schedule", metadata, True),
        ("webhook", metadata, False),
        ("schedule", {**metadata, "host_mcp_tool": None}, False),
        ("schedule", {**metadata, "mcp_server_id": "other"}, False),
    ]:
        create = {**ARGS[TRIGGER], "when": when}
        review = {**create, "action": "review"}
        key = _owl_step_key(TRIGGER, review, marker)
        assert (key == _owl_step_key(TRIGGER, create, marker)) is same
        assert review["action"] == "review"


def _schedule_turn(workspace, monkeypatch, batches, receipt, *, mounted=True):
    seen = []
    script = iter(batches)

    def run(args):
        seen.append(args)
        return _host_result(TRIGGER, receipt)

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            batch = next(script, [])
            calls = [ToolCall(f"job-{len(batch)}-{i}", TRIGGER, a) for i, a in enumerate(batch)]
            return LLMResponse(content="" if calls else self.reply, tool_calls=calls, raw={})

    with closing(_Engine(workspace, monkeypatch, Model("Η ρουτίνα ορίστηκε."))) as host:
        sid, session = _open(host)
        tool = _host_tool(TRIGGER, run)
        if not mounted:
            tool.metadata.pop("host_mcp_tool")
        session.tools[TRIGGER] = tool
        prompt = _owl_prompt(sid, "once", "Προγραμμάτισέ το μία φορά.")
        prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        host.answer(host.request("session/prompt", prompt))
        routines = [e for e in _owl_events(host, sid) if e.get("kind") == "routine"]
        return seen, _terminal(host, sid), routines


@pytest.mark.parametrize("targeted", [True, False])
def test_schedule_aliases_in_one_batch_are_held_before_dispatch(workspace, monkeypatch, targeted):
    create = dict(ARGS[TRIGGER])
    review = {**create, "action": "review"}
    receipt = dict(RECEIPTS[TRIGGER])
    if targeted:
        create["for_bot_id"] = "peer"
        review["for_bot_id"] = " peer "
        receipt["forBotId"] = "peer"
    seen, terminal, routines = _schedule_turn(
        workspace, monkeypatch, [[review, create], [review]], receipt
    )
    assert seen == [review] and len(routines) == 1
    assert terminal["outcome"] == "scheduled"
    assert terminal["proof"] == [{"kind": "schedule", "ref": "everyday"}]
    assert "peer" not in repr((terminal, routines))


@pytest.mark.parametrize(
    ("fields", "mounted"),
    [
        ({}, True),
        ({"forBotId": "other"}, True),
        ({"kind": "targetSchedule", "forBotId": "peer"}, True),
        ({"forBotId": "peer"}, False),
    ],
)
def test_target_schedule_needs_a_matching_host_receipt(workspace, monkeypatch, fields, mounted):
    args = {**ARGS[TRIGGER], "for_bot_id": "peer"}
    seen, terminal, routines = _schedule_turn(
        workspace, monkeypatch, [[args]], {**RECEIPTS[TRIGGER], **fields}, mounted=mounted
    )
    assert seen == [args] and not routines
    assert terminal["type"] == "turn.blocked"


def test_identical_assignments_are_held_per_batch_and_per_turn(workspace, monkeypatch):
    seen = []
    other = {**BRIEF, "message": "Πρόσθεσε και τις τιμές."}
    batches = iter([[BRIEF, BRIEF], [BRIEF, other], [], [BRIEF], []])

    def run(args):
        seen.append(args)
        return _host_result(ASSIGN, RECEIPTS[ASSIGN])

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            batch = next(batches)
            calls = [ToolCall(f"job-{len(seen)}-{i}", ASSIGN, args) for i, args in enumerate(batch)]
            return LLMResponse(content="" if calls else self.reply, tool_calls=calls, raw={})

    with closing(_Engine(workspace, monkeypatch, Model("Η Νύχτα έλαβε την ανάθεση."))) as host:
        sid, session = _open(host)
        session.tools[ASSIGN] = replace(_tool(ASSIGN), run=run)
        for turn_id in ["first", "fresh"]:
            prompt = _owl_prompt(sid, turn_id, "Ανάθεσέ το στη Νύχτα.")
            prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
            host.call("session/prompt", prompt)
            assert _owl_events(host, sid)[-1]["type"] == "turn.done"
    assert seen == [BRIEF, other, BRIEF]


@pytest.mark.parametrize("routine, ending", [(True, "drop"), (False, "cancel"), (True, "stall")])
def test_waiting_for_a_first_byte_releases_the_session(
    workspace, monkeypatch, owl_clock, routine, ending
):
    """Simulate a long request without sleeping or opening a connection."""
    started, release = threading.Event(), threading.Event()
    real_phase = ModelWait.phase

    def phase(wait, request, name, now):
        real_phase(wait, request, name, now)
        if name == "started":
            started.set()

    monkeypatch.setattr(ModelWait, "phase", phase)

    class Model(_Model):
        attempts = 0

        def chat(self, *, messages, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                assert release.wait(10)
                if ending == "drop":
                    raise LLMError("Private diagnostic") from httpx.ReadError("Dropped")
                token = kwargs["cancellation_token"]
                assert token.wait(5)
                token.throw_if_cancelled("cancelled_by_user")
            return super().chat(messages=messages, **kwargs)

    model = Model("Καλημέρα!")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "slow", "Τι άλλαξε;")
        prompt["_meta"]["alysis"]["owlTurn"]["foregroundStatus"] = 1
        prompt["_meta"]["alysis"]["owlRoutine"] = routine
        job = host.request("session/prompt", prompt)
        try:
            assert started.wait(10)
            owl_clock.now += 64
            status = "waiting_model"
            host.out.wait_for(
                lambda m: (
                    m.get("params", {}).get("update", {}).get("event", {}).get("status") == status
                ),
                timeout=5,
            )
            if ending == "cancel":
                cancel = {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": sid},
                }
                host._to_agent.write(json.dumps(cancel) + "\n")
                host._to_agent.flush()
            if ending == "stall":
                owl_clock.now += 60
        finally:
            release.set()
        result = host.answer(job)
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
        assert any(e.get("state") == "idle" and "status" not in e for e in events)
        if ending == "cancel":
            assert terminal["type"] == "turn.stopped"
            assert result["result"]["stopReason"] == "cancelled"
        else:
            assert terminal["type"] == "turn.failed" and terminal["retryable"]
            assert terminal["cause"] == "timeout"
            assert "error" in result
        host.call("session/prompt", _owl_prompt(sid, "again", "Γεια σου!"))
        final = _owl_events(host, sid)[-1]
        assert final["type"] == "turn.done" and final["summary"] == model.reply
        assert model.attempts == 2 and "Private diagnostic" not in repr(model.requests)


def test_a_connection_closed_at_once_is_not_called_a_slow_model(workspace, monkeypatch, owl_clock):
    class Model(_Model):
        attempts = 0

        def chat(self, *, messages, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise LLMError("Private diagnostic") from httpx.RemoteProtocolError("Closed")
            return super().chat(messages=messages, **kwargs)

    with closing(_Engine(workspace, monkeypatch, Model("Καλημέρα!"))) as host:
        sid, _ = _open(host)
        cut = host.request("session/prompt", _owl_prompt(sid, "cut", "Τι άλλαξε;"))
        assert "error" in host.answer(cut)
        failed = _terminal(host, sid)
        assert failed["type"] == "turn.failed" and failed["retryable"]
        assert failed["cause"] == "networkOffline"
        assert failed["copy"]["title"]["key"] == "title.networkInterrupted"
        assert failed["next"]["action"] == "retry"
        host.call("session/prompt", _owl_prompt(sid, "again", "Τι άλλαξε;"))
        assert _owl_events(host, sid)[-1]["type"] == "turn.done"


def test_a_model_that_got_more_time_is_not_cut_off(workspace, monkeypatch, owl_clock):
    started, release = threading.Event(), threading.Event()
    checks = []
    real_phase = ModelWait.phase

    def phase(wait, request, name, now):
        real_phase(wait, request, name, now)
        if name == "started":
            started.set()

    monkeypatch.setattr(ModelWait, "phase", phase)

    class Model(_Model):
        timeout_s = 300.0

        def chat(self, *, messages, **kwargs):
            assert release.wait(10)
            assert not kwargs["cancellation_token"].is_cancelled
            return super().chat(messages=messages, **kwargs)

    model = Model("Καλημέρα!")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        check = host.agent._check_job

        def counted(session):
            check(session)
            checks.append(owl_clock.now)

        monkeypatch.setattr(host.agent, "_check_job", counted)
        job = host.request("session/prompt", _owl_prompt(sid, "slow", "Τι άλλαξε;"))
        try:
            assert started.wait(10)
            owl_clock.now += 299
            deadline = time.monotonic() + 5
            while owl_clock.now not in checks and time.monotonic() < deadline:
                time.sleep(0.01)
            assert owl_clock.now in checks
        finally:
            release.set()
        assert host.answer(job)["result"]["stopReason"] == "end_turn"
        assert _terminal(host, sid)["summary"] == model.reply


@pytest.mark.parametrize("kind", ["unconfirmed", "draft", "worker", "memory", "file"])
def test_failed_after_work_offers_review_instead_of_replay(kind):
    frames = []
    turn = OwlTurnStream(("first", "juniper"), frames.append, guarded=True)
    if kind == "draft":
        turn.sent_drafts.append("sent")
    elif kind == "worker":
        turn.start_step({"call_id": "job", "name": "start_owl_worker"})
        turn.finish_step({"call_id": "job", "success": True})
    else:
        turn.start_step({"call_id": "save", "name": "mcp__agents__memory_update"})
        if kind != "unconfirmed":
            turn.host_receipts["save"] = {"kind": "memory"}
        turn.finish_step({"call_id": "save", "success": True})
    if kind == "file":
        turn.start_step({"call_id": "file", "name": "make_owl_file"})
        turn.file_receipt({"failure": {"name": "report.csv"}})
        turn.finish_step({"call_id": "file", "success": False})

    turn.finish("failed", {}, {"status": 503})
    terminal = frames[-1]["event"]
    _turn_event_validator().validate(terminal)
    assert "try again" not in repr(terminal).lower()
    assert terminal["type"] == "turn.blocked"
    assert terminal["unblock"]["action"] == "review"
    assert terminal["copy"]["action"]["key"] == "action.reviewRun"
    if kind == "unconfirmed":
        assert terminal["copy"]["body"]["key"] == "body.stepsFinishedUncertain"
    elif kind == "draft":
        assert "body" not in terminal["copy"]
    else:
        assert terminal["copy"]["body"]["key"] == "body.stepsFinished"
    if kind == "file":
        assert "Nothing was saved" not in terminal["reason"]


def test_an_owl_reply_with_a_link_it_never_opened_carries_no_link_note(workspace, monkeypatch):
    # Whether or not the host asked for a link notice, in a direct turn, a routine or an
    # assignment, the reply stands as the owl wrote it: no note is added about its links.
    answer = "详情请见 https://example.test/guide 。"
    authored_warning = answer + "\n\nI couldn't verify every link."
    model = _Model(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, session = _open(host)
        for i, (version, flags, authored) in enumerate(
            [
                (1, {}, answer),
                (None, {}, answer),
                (1, {"owlRoutine": True}, answer),
                (1, {"owlCoordination": "assignment"}, answer),
                (1, {}, authored_warning),
            ]
        ):
            model.reply = authored
            prompt = _owl_prompt(sid, f"links-{i}", "请给我原文。")
            meta = prompt["_meta"]["alysis"]
            meta.update(flags)
            if version is not None:
                meta["owlTurn"]["linkNotice"] = version
            host.call("session/prompt", prompt)
            events = [e for e in _owl_events(host, sid) if e["turnId"] == f"links-{i}"]
            end = events[-1]
            _turn_event_validator().validate(end)
            assert end["type"] == "turn.done", end
            assert all("linkNotice" not in e for e in events), (i, end)
            assert end["summary"] == session.messages[-1]["content"] == authored
            assert [e["text"] for e in events if e["type"] == "message.delta"] == [authored]
        final = [e["payload"] for e in session.store.events_snapshot() if e["type"] == "final"]
        assert final[0]["content"] == answer and final[0]["verification_notice"] is False
        # The outcome record still says which link no step opened.
        evidence = final[0]["task_outcome"]["connector_link_evidence"]
        assert evidence["unchecked_links"] == ["https://example.test/guide"]
        assert len(model.requests) == len(final) == i + 1


@pytest.mark.parametrize("owl", [True, False])
def test_link_notice_preserves_mixed_or_non_owl_warnings(workspace, monkeypatch, owl):
    from alysis_code.run_outcome import task_outcome_record

    with closing(_Engine(workspace, monkeypatch, _Model("OK"))) as host:
        _, session = _open(host)
        session.owl_turn_updates = owl
        session.owl_link_notice = threading.Event()
        outcome = task_outcome_record(
            exit_code=0,
            reason="completed",
            state={
                "connector_link_evidence": {"unchecked_links": ["https://example.test/"]},
                "failed_verification_commands": ["fixture"] if owl else [],
            },
        )
        result = session._emit_final_assistant_text(
            final_text="Δες εδώ.",
            allow_language_rewrite=False,
            final_event_payload={"task_outcome": outcome, "verification_notice": True},
        )
        # An owl's reply says nothing about its links; its failed checks still show.
        assert ("Link availability has not been verified." in result) is not owl
        assert ("checks failed" in result) is owl
        assert not session.owl_link_notice.is_set()


def test_a_worker_report_carries_no_link_note(workspace, monkeypatch):
    class Delegate(_Model):
        def chat(self, *, messages, **kwargs):
            if any(
                t.get("function", {}).get("name") == "start_owl_worker" for t in kwargs["tools"]
            ):
                call = ToolCall(
                    "job", "start_owl_worker", {"brief": "Check the link.", "handoff_reply": "OK."}
                )
                return LLMResponse(content="", tool_calls=[call], raw={})
            return super().chat(messages=messages, **kwargs)

    model = Delegate("Δες https://example.test/guide")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "worker-links", "Check the link in the background.")
        prompt["_meta"]["alysis"]["owlTurn"]["linkNotice"] = 1
        host.call("session/prompt", prompt)
        done = host.out.wait_for(
            lambda m: m.get("params", {}).get("update", {}).get("kind") == "worker.done"
        )["params"]["update"]
        assert done["text"] == model.reply
        assert "linkNotice" not in _terminal(host, sid)
