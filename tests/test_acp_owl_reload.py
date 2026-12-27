"""Follow-ups with real ACP, bridge and session persistence. Only the model is simulated."""

import json
import os
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.acp import worker_slots
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.surface.types import ApprovalRequest
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace

CASES = [
    (
        "Vergleiche die Quellen.",
        "Wie viel ist 17 mal 23?",
        "Die zweite Quelle stammt aus dem Vorjahr.",
    ),
    ("Σύγκρινε τις πηγές.", "Πόσο κάνει 17 επί 23;", "Η δεύτερη πηγή είναι περσινή."),
    ("请比较这些资料。", "17乘23是多少？", "第二份资料是去年的。"),
    ("Compare the sources.", "What is 17 times 23?", "The second source is from last year."),
]


class Background(_Model):
    def __init__(self, report, *, jobs=1, worker_model=None):
        super().__init__(report)
        self.started = threading.Event()
        self.release = threading.Event()
        self.launched = False
        self.jobs = jobs
        self.worker_model = worker_model
        self.request_access = None

    def chat(self, *, messages, tools=None, **kwargs):
        if not self.launched:
            self.launched = True
            return LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        f"job-{i}",
                        "start_owl_worker",
                        {
                            "brief": messages[-1]["content"] + f" ({i})",
                            "handoff_reply": "✓",
                            **({"model": self.worker_model} if self.worker_model else {}),
                        },
                    )
                    for i in range(self.jobs)
                ],
                raw={},
            )
        if any(t["function"]["name"] == "start_owl_worker" for t in tools or []):
            return LLMResponse(content="391", tool_calls=[], raw={})
        self.started.set()
        if self.request_access:
            self.request_access()
        assert self.release.wait(60)
        return super().chat(messages=messages)


def setup(engine):
    params = engine.setup("")
    params["_meta"]["alysis"].update(
        owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juniper"}, replay=False
    )
    return params


def load(engine, sid, params):
    return engine.call("session/load", {**params, "sessionId": sid})


def update(message):
    return message.get("params", {}).get("update", {})


def ended(engine, worker):
    return update(
        engine.out.wait_for(
            lambda m: (
                update(m).get("kind") == "worker.done" and update(m)["message_id"] == worker.id
            ),
            timeout=60,
        )
    )


def send(engine, message):
    engine._to_agent.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    engine._to_agent.flush()


@pytest.mark.parametrize(("task", "question", "report"), CASES)
@pytest.mark.parametrize("reload", ["none", "same", "title"])
def test_live_load_keeps_background_job(workspace, monkeypatch, task, question, report, reload):
    model = Background(report)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", task))
            assert model.started.wait(5)
            activity = engine.agent._owl_activity
            (worker,) = activity.workers.values()
            owner = engine.agent._sessions[sid]
            child = engine.agent._sessions[worker.child_id]
            if reload == "title":
                params["_meta"]["alysis"]["owlProfile"].update(title="Apis", otherChoice="另一项")
            if reload != "none":
                load(engine, sid, params)
                refreshed = engine.agent._sessions[sid]
                assert (refreshed is owner) == (reload == "same")
                assert refreshed.owl_profile.title == ("Apis" if reload == "title" else "")
                load(engine, sid, params)
                assert engine.agent._sessions[sid] is refreshed
            engine.call("session/prompt", _owl_prompt(sid, "second", question))
            assert _owl_events(engine, sid)[-1]["summary"] == "391"
            assert activity.active(sid) and not worker.cancelled
            assert engine.agent._sessions[worker.child_id] is child
        finally:
            model.release.set()
        result = ended(engine, worker)
        assert result["turnId"] == "first" and result["text"] == report
        assert [
            u["kind"]
            for u in engine.updates(sid)
            if u.get("kind") in {"worker.failed", "worker.done", "worker.cancelled", "owl.message"}
        ] == ["worker.done"]


def test_queue_and_non_default_selection_survive_a_profile_refresh(workspace, monkeypatch):
    monkeypatch.setattr(worker_slots, "CAPACITY", 1)
    model = Background("Two references.", jobs=2)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        engine.agent._model_catalog = lambda: ("test-model", "other-model")
        sid = engine.call("session/new", params)["sessionId"]
        engine.call("session/set_model", {"sessionId": sid, "modelId": "other-model"})
        engine.call("session/set_mode", {"sessionId": sid, "modeId": "read_only"})
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Prüfe beide Berichte."))
            assert model.started.wait(5)
            running, queued = engine.agent._owl_activity.workers.values()
            assert (running.state, queued.state) == ("running", "queued")
            params["_meta"]["alysis"]["owlProfile"]["title"] = "Apis"
            load(engine, sid, params)
            assert engine.agent._sessions[sid].model == "other-model"
            assert engine.agent._sessions[sid].mode_id == "read_only"
            assert engine.agent._sessions[running.child_id].model == "other-model"
        finally:
            model.release.set()
        for worker in (running, queued):
            assert ended(engine, worker)["text"] == model.reply


@pytest.mark.parametrize(
    "change",
    ["approvalMode", "owlId", "localCommands", "workspace", "generalAssistant", "chiefOfStaff"],
)
def test_changed_access_stops_without_a_restart_notice(workspace, monkeypatch, change):
    model = Background("No stale report.")
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Πηγές;"))
            assert model.started.wait(5)
            (worker,) = engine.agent._owl_activity.workers.values()
            info = params["_meta"]["alysis"]
            if change == "workspace":
                other = workspace.parent / "separate"
                other.mkdir()
                params["cwd"] = str(other)
            elif change == "localCommands":
                info[change] = False
            elif change in {"generalAssistant", "chiefOfStaff"}:
                info["owlProfile"][change] = True
            else:
                info["owlProfile"][change] = "different"
            if change in {"owlId", "workspace"}:
                reply = engine.answer(engine.request("session/load", {**params, "sessionId": sid}))
                assert reply.get("error", {}).get("code") == -32002
            else:
                load(engine, sid, params)
            assert worker.cancelled
            assert not any(
                u.get("kind") in {"worker.failed", "owl.message", "worker.done"}
                for u in engine.updates(sid)
            )
        finally:
            model.release.set()
    with closing(_Engine(workspace, monkeypatch, model)) as again:
        load(again, sid, setup(again))
        assert not again.updates(sid)


@pytest.mark.parametrize("stop", [False, True])
def test_pending_child_decision_stays_on_its_assignment(workspace, monkeypatch, stop):
    model = Background("Checked the sources.")
    decisions = []
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        activity = engine.agent._owl_activity

        def ask():
            (worker,) = activity.workers.values()
            surface = activity.engine_sessions[worker.child_id].surface
            decision = surface.request_approval(
                ApprovalRequest(kind="file_read", reason="check", preview="Read notes")
            )
            decisions.append(decision.allow)

        model.request_access = ask
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Prüfe die Quellen."))
            request = engine.out.wait_for(
                lambda m: m.get("method") == "session/request_permission", timeout=5
            )
            (worker,) = activity.workers.values()
            assert request["params"]["_meta"]["alysis"]["owlWorker"]["id"] == worker.id
            assert any(
                u.get("presence", {}).get("code") == "waiting_approval" for u in engine.updates(sid)
            )
            params["_meta"]["alysis"]["owlProfile"]["title"] = "Updated"
            load(engine, sid, params)
            if stop:
                send(
                    engine,
                    {
                        "method": "session/cancel",
                        "params": {
                            "sessionId": sid,
                            "_meta": {
                                "alysis": {"command": {"type": "turn.stop", "turnId": "first"}}
                            },
                        },
                    },
                )
            send(
                engine,
                {
                    "id": request["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": "allow"}},
                },
            )
        finally:
            model.release.set()
        if stop:
            engine.out.wait_for(lambda m: update(m).get("kind") == "worker.cancelled", timeout=5)
            assert not any(decisions)
        else:
            assert ended(engine, worker)["text"] == model.reply
            assert decisions == [True]
        assert not any(u.get("kind") == "worker.failed" for u in engine.updates(sid))


def _exit_with_work(folder):
    # This subprocess exits without cleanup, leaving two actual durable job records.
    import socket

    def offline(*args):
        raise AssertionError("Unexpected network access")

    socket.socket.connect = offline
    patch = pytest.MonkeyPatch()
    patch.setattr(worker_slots, "CAPACITY", 1)
    path = workspace.__wrapped__(folder, patch)
    model = Background("Unpublished", jobs=2)
    engine = _Engine(path, patch, model)
    sid = engine.call("session/new", setup(engine))["sessionId"]
    engine.call("session/prompt", _owl_prompt(sid, "first", "请比较资料。"))
    assert model.started.wait(5)
    running, queued = engine.agent._owl_activity.workers.values()
    assert (running.state, queued.state) == ("running", "queued")
    (folder / "jobs.json").write_text(json.dumps([sid, running.id, queued.id]))
    os._exit(0)


def test_process_restart_reports_each_orphan_once_before_load_reply(workspace, monkeypatch):
    folder = workspace.parent / "initial"
    folder.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from pathlib import Path; import sys; sys.path.insert(0,sys.argv[1]); "
            "from test_acp_owl_reload import _exit_with_work; _exit_with_work(Path(sys.argv[2]))",
            str(Path(__file__).parent),
            str(folder),
        ],
        check=True,
        timeout=30,
    )
    sid, *jobs = json.loads((folder / "jobs.json").read_text())
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(folder / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(folder / "data"))
    model = _Model("391")
    with closing(_Engine(folder / "owl", monkeypatch, model)) as engine:
        params = setup(engine)
        load(engine, sid, params)
        messages = engine.out.messages
        assert "result" in messages[-1]
        failed = [update(m) for m in messages[:-1] if update(m).get("kind") == "worker.failed"]
        assert {u["message_id"] for u in failed} == set(jobs)
        assert all(
            u["worker"]["owl_id"] == "juniper"
            and u["reason"] == "interrupted"
            and u["code"] == "worker_interrupted"
            and "text" not in u
            for u in failed
        )
        assert not model.requests
        for index, (_, question, _) in enumerate(CASES):
            load(engine, sid, params)
            engine.call("session/prompt", _owl_prompt(sid, f"next-{index}", question))
        assert [
            u["kind"]
            for u in engine.updates(sid)
            if u.get("kind") in {"worker.failed", "owl.message"}
        ] == ["worker.failed"] * 2
    with closing(_Engine(folder / "owl", monkeypatch, model)) as again:
        load(again, sid, setup(again))
        assert not again.updates(sid)


def test_failed_rebind_does_not_invent_a_restart(workspace, monkeypatch):
    from alysis_code.acp.agent import invalid_params

    monkeypatch.setattr(worker_slots, "CAPACITY", 1)
    model = Background("No stale result.", jobs=2)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Quellen prüfen."))
            assert model.started.wait(5)
            jobs = {w.id for w in engine.agent._owl_activity.workers.values()}
            params["_meta"]["alysis"]["owlProfile"]["title"] = "Changed"
            call = engine.agent._call

            def reject(method, *args, **kwargs):
                if method == "session.create":
                    raise invalid_params("test rebind failure")
                return call(method, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(engine.agent, "_call", reject)
                failure = engine.answer(
                    engine.request("session/load", {**params, "sessionId": sid})
                )
                assert "error" in failure
            load(engine, sid, params)
            load(engine, sid, params)
            failures = [u for u in engine.updates(sid) if u.get("kind") == "worker.failed"]
            assert all(u.get("code") == "worker_failed" for u in failures)
            assert len(failures) == 2 and {f["message_id"] for f in failures} == jobs
        finally:
            model.release.set()


def test_reload_and_question_while_foreground_and_worker_are_both_active(workspace, monkeypatch):
    launched, release = threading.Event(), threading.Event()

    class Overlap(Background):
        def chat(self, *, messages, tools=None, **kwargs):
            if not self.launched:
                self.launched = True
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall("job", "start_owl_worker", {"brief": "Prüfe die Quellen."})
                    ],
                    raw={},
                )
            if any(t["function"]["name"] == "start_owl_worker" for t in tools or []):
                launched.set()
                assert release.wait(10)
                return LLMResponse(content="Die Prüfung läuft.", tool_calls=[], raw={})
            if (
                any(t["function"]["name"] == "make_owl_file" for t in tools or [])
                or self.started.is_set()
            ):
                return LLMResponse(content="391", tool_calls=[], raw={})
            return super().chat(messages=messages, tools=tools)

    model = Overlap("Die zweite Quelle ist älter.")
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        first = engine.request("session/prompt", _owl_prompt(sid, "first", "Quellen prüfen."))
        try:
            assert launched.wait(5) and model.started.wait(5)
            (worker,) = engine.agent._owl_activity.workers.values()
            owner = engine.agent._sessions[sid]
            load(engine, sid, params)
            assert engine.agent._sessions[sid] is owner
            engine.call("session/prompt", _owl_prompt(sid, "other", "17乘23是多少？"))
            assert any(e.get("summary") == "391" for e in _owl_events(engine, sid))
            assert not worker.cancelled
        finally:
            release.set()
            model.release.set()
        assert "result" in engine.answer(first)
        assert ended(engine, worker)["text"] == model.reply
        assert sum(m.get("id") == first for m in engine.out.messages) == 1


def test_new_parent_mcp_credentials_do_not_travel_to_the_child(workspace, monkeypatch):
    # Observe the actual session setup without starting any MCP transport.
    model = Background("Vérifié.")
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        opened = []
        create = engine.agent._create_session_fn

        def isolated(**kwargs):
            servers = kwargs.pop("host_mcp_servers", ())
            opened.append([s.headers["X-Test-Generation"] for s in servers])
            return create(**kwargs)

        engine.agent._create_session_fn = isolated
        params = setup(engine)
        params["mcpServers"] = [
            {
                "type": "http",
                "name": "notes",
                "url": "https://example.invalid/notes",
                "headers": [{"name": "X-Test-Generation", "value": "one"}],
            }
        ]
        sid = engine.call("session/new", params)["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Sources ?"))
            assert model.started.wait(5)
            (worker,) = engine.agent._owl_activity.workers.values()
            params["mcpServers"][0]["headers"][0]["value"] = "two"
            load(engine, sid, params)
            load(engine, sid, params)
            assert opened == [["one"], [], ["two"]]
        finally:
            model.release.set()
        assert ended(engine, worker)["text"] == model.reply


def test_selected_child_model_survives_reload_but_lost_source_stops_it(workspace, monkeypatch):
    from types import SimpleNamespace

    from alysis_code.ai_sources import AiSources, SourceCatalog
    from alysis_code.ide import stdio_bridge
    from tests.test_acp_sources import _World

    monkeypatch.setattr(
        "alysis_code.agent.session.resolve_api_key",
        lambda cfg: SimpleNamespace(key="fixture", source="fixture"),
    )
    world = _World(workspace.parent, monkeypatch)

    def config():
        cfg = world.config()
        cfg.stream = False
        cfg.skills_auto_invoke = False
        return cfg

    monkeypatch.setattr(stdio_bridge, "load_config", config)
    model = Background("Bericht", worker_model="seeing")
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        engine.agent._provided_catalog = SourceCatalog(
            read=lambda: AiSources(tuple(world.connected.values()), active=world.active),
            connected=lambda: frozenset(world.connected),
        )
        engine.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"_meta": {"alysis": {"aiSources": True}}},
            },
        )
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        try:
            engine.call("session/prompt", _owl_prompt(sid, "first", "Quellen prüfen."))
            assert model.started.wait(5)
            (worker,) = engine.agent._owl_activity.workers.values()
            child = engine.agent._sessions[worker.child_id]
            params["_meta"]["alysis"]["owlProfile"]["title"] = "Apis"
            load(engine, sid, params)
            assert engine.agent._sessions[sid].choice.model == "small"
            assert (
                engine.agent._sessions[worker.child_id] is child and child.choice.model == "seeing"
            )
            assert not worker.cancelled
            world.connected.pop("alysis")
            failure = engine.answer(engine.request("session/load", {**params, "sessionId": sid}))
            assert "error" in failure and worker.cancelled
        finally:
            model.release.set()
