"""Concurrent delegated work over the actual ACP bridge and session store."""

import threading
from contextlib import closing

import pytest

from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import Background, ended, load, send, setup, update
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace


class _Jobs(Background):
    def __init__(self):
        super().__init__("同一个结论。", jobs=5)
        self.started_jobs = [threading.Event() for _ in range(6)]
        self.finish_jobs = [threading.Event() for _ in range(6)]
        self.tools = {}
        self.replace = ""

    def chat(self, *, messages, tools=None, **kwargs):
        messages = [m for m in messages if m["role"] == "user"]
        available = {t["function"]["name"] for t in tools or []}
        if not self.launched or "start_owl_worker" in available:
            if self.replace:
                args = {
                    "brief": "Επανέλεγχος (5)",
                    "replace_task": self.replace,
                    "handoff_reply": "✓",
                }
                self.replace = ""
                return LLMResponse(
                    content="", tool_calls=[ToolCall("new", "start_owl_worker", args)], raw={}
                )
            return super().chat(messages=messages, tools=tools, **kwargs)
        (index,) = [i for i in range(6) if f"({i})" in messages[-1]["content"]]
        self.tools[index] = available
        self.started_jobs[index].set()
        assert self.finish_jobs[index].wait(60)
        return LLMResponse(content=self.reply, tool_calls=[], raw={})


def _stop(engine, sid, worker):
    send(
        engine,
        {
            "method": "session/cancel",
            "params": {"sessionId": sid, "_meta": {"alysis": {"stopOwlWorker": worker.id}}},
        },
    )
    engine.call("initialize", {"protocolVersion": 1})


def _cancelled(engine, worker):
    engine.out.wait_for(
        lambda m: (
            update(m).get("kind") == "worker.cancelled" and update(m)["worker"]["id"] == worker.id
        ),
        timeout=60,
    )


@pytest.mark.parametrize("scenario", ["complete", "replace_and_stop", "stop_queued"])
def test_one_terminal_per_assignment_across_reloads_and_stops(workspace, monkeypatch, scenario):
    model = _Jobs()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        params = setup(engine)
        sid = engine.call("session/new", params)["sessionId"]
        activity = engine.agent._owl_activity
        try:
            engine.call("session/prompt", _owl_prompt(sid, "start", "Διασταύρωσε τις πηγές."))
            assert all(event.wait(60) for event in model.started_jobs[:4])
            with activity.lock:
                workers = sorted(activity.workers.values(), key=lambda w: w.brief)
                assert [w.state for w in workers] == ["running"] * 4 + ["queued"]

            for title in ("Σημειώσεις", "笔记", "Quellen"):
                params["_meta"]["alysis"]["owlProfile"]["title"] = title
                load(engine, sid, params)
            engine.call("session/prompt", _owl_prompt(sid, "next", "17 × 23?"))

            order = [2, 4, 0, 3, 1]
            if scenario == "replace_and_stop":
                model.replace = workers[1].id
                engine.call("session/prompt", _owl_prompt(sid, "replace", "Επανέλεγχος"))
                with activity.lock:
                    workers.append(
                        next(w for w in activity.workers.values() if w.turn_id == "replace")
                    )
                model.finish_jobs[1].set()
                _cancelled(engine, workers[1])
                _stop(engine, sid, workers[3])
                model.finish_jobs[3].set()
                _cancelled(engine, workers[3])
                order = [5, 2, 4, 0]
            elif scenario == "stop_queued":
                _stop(engine, sid, workers[4])
                _cancelled(engine, workers[4])
                order = [2, 0, 3, 1]

            for index in order:
                assert model.started_jobs[index].wait(60)
                model.finish_jobs[index].set()
                assert ended(engine, workers[index])["text"] == model.reply
            # A late Stop and reload must not change a successful result.
            _stop(engine, sid, workers[order[0]])
            load(engine, sid, params)
        finally:
            for event in model.finish_jobs:
                event.set()

        terminals = [
            u
            for u in engine.updates(sid)
            if u.get("kind") in {"worker.done", "worker.failed", "worker.cancelled"}
        ]
        assert len(terminals) == len(workers)
        assert {u["worker"]["id"] for u in terminals} == {w.id for w in workers}
        assert [u["message_id"] for u in terminals if u["kind"] == "worker.done"] == [
            workers[i].id for i in order
        ]
        assert all(
            u["kind"] == "worker.done" or (u["kind"] == "worker.cancelled" and "text" not in u)
            for u in terminals
        )
        assert all(
            not names
            & {
                "shell_run",
                "fs_edit",
                "shell",
                "browser",
                "computer",
                "computer_use",
                "make_owl_file",
                "start_owl_worker",
                "fs_write",
                "apply_patch",
            }
            for names in model.tools.values()
        )
        if scenario == "stop_queued":
            assert 4 not in model.tools
        with activity.lock:
            assert not activity.workers and not activity.slots.heartbeat()
    with closing(_Engine(workspace, monkeypatch, model)) as resumed:
        load(resumed, sid, setup(resumed))
        assert not any(u.get("worker") for u in resumed.updates(sid))


@pytest.mark.parametrize("discard", [False, True])
def test_stop_survives_eof_while_provider_is_settling(workspace, monkeypatch, discard):
    model = Background("Do not publish.")
    engine = _Engine(workspace, monkeypatch, model)
    try:
        sid = engine.call("session/new", setup(engine))["sessionId"]
        engine.call("session/prompt", _owl_prompt(sid, "start", "Διασταύρωσε τις πηγές."))
        assert model.started.wait(60)
        (worker,) = engine.agent._owl_activity.workers.values()
        if discard:
            send(engine, {"method": "_alysis/owls/discardWorkers", "params": {"sessionId": sid}})
            engine.call("initialize", {"protocolVersion": 1})
        else:
            _stop(engine, sid, worker)
        assert worker.cancelled and worker.cancel_sent
        assert worker.state == "running"
    finally:

        def finish_after_eof():
            engine.agent._closed.wait(60)
            model.release.set()

        release = threading.Thread(target=finish_after_eof)
        release.start()
        engine.close()
        release.join()

    with closing(_Engine(workspace, monkeypatch, model)) as resumed:
        for _ in range(2):
            load(resumed, sid, setup(resumed))
        (terminal,) = [u for u in resumed.updates(sid) if u.get("worker")]
        assert terminal["kind"] == "worker.cancelled"
        assert terminal["worker"]["id"] == worker.id and "text" not in terminal
        assert not resumed.agent._sessions[sid].pending_worker_reports
    with closing(_Engine(workspace, monkeypatch, model)) as again:
        load(again, sid, setup(again))
        assert not any(u.get("worker") for u in again.updates(sid))
