"""Real ACP sessions at the file worker's approval and publication boundaries."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.acp import owl_worker_files as files
from alysis_code.config import _data_dir
from tests.test_acp_owl_reload import load
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_worker_files import (
    CONTENT,
    NAME,
    SOURCE,
    SUMMARY,
    Author,
    answer,
    approval,
    launch,
    setup,
    wait,
)


def _exit_at(folder, stage):
    def offline(*args):
        raise AssertionError("Unexpected network access")

    socket.socket.connect = socket.socket.connect_ex = offline
    patch = pytest.MonkeyPatch()
    path = workspace.__wrapped__(folder, patch)
    engine = _Engine(path, patch, Author())
    sid = launch(engine)
    ask = approval(engine)
    job = ask["params"]["_meta"]["alysis"]["owlWorker"]
    (folder / "job.json").write_text(json.dumps([sid, job]))
    if stage == "pending":
        os._exit(0)

    publish = files.Assignment._publish

    def exit_after_publication(self, *args):
        publish(self, *args)
        assert self.artifact
        os._exit(0)

    patch.setattr(files.Assignment, "_publish", exit_after_publication)
    answer(engine, ask)
    wait(engine, "worker.done")
    raise AssertionError("The process should exit before sending the receipt")


@pytest.mark.parametrize("stage", ["pending", "committed"])
def test_crash_never_replays_a_file_job(workspace, monkeypatch, stage):
    folder = workspace.parent / "initial"
    folder.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from pathlib import Path; import sys; sys.path.insert(0,sys.argv[1]); "
            "from test_owl_worker_restart import _exit_at; _exit_at(Path(sys.argv[2]), sys.argv[3])",
            str(Path(__file__).parent),
            str(folder),
            stage,
        ],
        check=True,
        timeout=30,
    )
    sid, job = json.loads((folder / "job.json").read_text())
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(folder / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(folder / "data"))
    path = _data_dir() / "owl-outputs" / job["file"]["path"]
    if stage == "committed":
        assert path.read_text(encoding="utf-8") == CONTENT
        before = path.stat()

    model = Author()
    failures = []
    for _ in range(2):
        with closing(_Engine(folder / "owl", monkeypatch, model)) as engine:
            for _ in range(2):
                reply = load(engine, sid, setup(engine))
                assert engine.agent._sessions[sid].worker_outputs[SOURCE] == NAME
                results = reply["_meta"]["alysis"].get("owlWorkerResults", [])
                if stage == "pending":
                    assert not results and not path.exists()
                else:
                    (done,) = results
                    assert done["kind"] == "worker.done" and done["artifact"]["verified"]
                    assert done["message_id"] == job["id"] and done["sourceId"] == SOURCE
                    assert path.stat().st_ino == before.st_ino
                    assert path.stat().st_mtime_ns == before.st_mtime_ns
                    assert list(path.parent.glob("*")) == [path]
            assert not any(
                m.get("method") == "session/request_permission" for m in engine.out.messages
            )
            failures.extend(u for u in engine.updates(sid) if u.get("worker"))
    assert not model.calls
    if stage == "pending":
        (interrupted,) = failures
        assert interrupted["kind"] == "worker.failed"
        assert (
            interrupted["reason"] == "interrupted" and interrupted["code"] == "worker_interrupted"
        )
        assert interrupted["message_id"] == job["id"] and interrupted["sourceId"] == SOURCE
        assert (
            interrupted["worker"]["writes_file"] is True and interrupted["worker"]["brief"] == NAME
        )
    else:
        assert not failures


@pytest.mark.parametrize("change", ["title", "access", "discard"])
def test_pending_file_grant_stays_with_its_live_assignment(workspace, monkeypatch, change):
    from tests.test_acp_owl_reload import send

    model = Author()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine)
        ask = approval(engine)
        job = ask["params"]["_meta"]["alysis"]["owlWorker"]
        path = _data_dir() / "owl-outputs" / job["file"]["path"]
        params = setup(engine)
        profile = params["_meta"]["alysis"]["owlProfile"]
        if change == "discard":
            send(engine, {"method": "_alysis/owls/discardWorkers", "params": {"sessionId": sid}})
            wait(engine, "worker.cancelled")
        if change == "access":
            profile["approvalMode"] = "full"
        for title in ("Σημειώσεις", "笔记"):
            profile["title"] = title
            load(engine, sid, params)
        answer(engine, ask)
        if change == "title":
            assert wait(engine, "worker.done")["message_id"] == job["id"]
            assert path.read_text(encoding="utf-8") == CONTENT
        assert (
            sum(m.get("method") == "session/request_permission" for m in engine.out.messages) == 1
        )
        assert not any(u.get("kind") == "worker.failed" for u in engine.updates(sid))
    with closing(_Engine(workspace, monkeypatch, model)) as again:
        reply = load(again, sid, params)
        assert not any(u.get("worker") for u in again.updates(sid))
        assert SOURCE in again.agent._sessions[sid].worker_outputs
        if change != "title":
            assert not path.exists()
            assert "owlWorkerResults" not in reply["_meta"]["alysis"]


def test_eof_drops_pending_grant_and_frees_capacity_for_reconnect(workspace, monkeypatch):
    from alysis_code.acp import worker_slots
    from tests.test_acp_agent import _owl_prompt
    from tests.test_acp_owl_reload import Background

    monkeypatch.setattr(worker_slots, "CAPACITY", 1)
    with closing(_Engine(workspace, monkeypatch, Author())) as engine:
        sid = launch(engine)
        job = approval(engine)["params"]["_meta"]["alysis"]["owlWorker"]
        path = _data_dir() / "owl-outputs" / job["file"]["path"]
        slots = engine.agent._owl_activity.slots
        assert slots.enqueue("juniper", "also-queued")
        other = worker_slots.WorkerSlots(slots.path)
        other.enqueue("different-owl", "unrelated")
        assert other.claim("different-owl", "unrelated")

    model = Background("Νέα πηγή.")
    with closing(_Engine(workspace, monkeypatch, model)) as resumed:
        for _ in range(2):
            load(resumed, sid, setup(resumed))
        (failure,) = [u for u in resumed.updates(sid) if u.get("worker")]
        assert failure["code"] == "worker_interrupted" and failure["message_id"] == job["id"]
        assert not path.exists()
        assert not slots.heartbeat()
        assert other.heartbeat() == {"unrelated"}
        try:
            resumed.call("session/prompt", _owl_prompt(sid, "new", "Βρες πηγές."))
            assert model.started.wait(3), "Previous Engine still occupies the worker slot"
        finally:
            model.release.set()
        assert wait(resumed, "worker.done")["text"] == model.reply
        assert not any(
            m.get("method") == "session/request_permission" for m in resumed.out.messages
        )


@pytest.mark.parametrize("cut", ["verified", "stopped", "uncertain"])
def test_retirement_keeps_one_file_outcome_across_reconnect(workspace, monkeypatch, cut):
    from tests.test_owl_worker_concurrency import _stop

    # Keep the child alive after the tool returns, while a changed access profile
    # retires its parent. The approved output already has a durable intent.
    ready, release = threading.Event(), threading.Event()

    class Finishing(Author):
        def chat(self, **kwargs):
            if len(self.calls) == 2:  # Parent delegated, child submitted the output.
                ready.set()
                assert release.wait(10)
            return super().chat(**kwargs)

    model = Finishing()
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        sid = launch(engine)
        ask = approval(engine)
        job = ask["params"]["_meta"]["alysis"]["owlWorker"]
        path = _data_dir() / "owl-outputs" / job["file"]["path"]
        activity = engine.agent._owl_activity
        worker = activity.workers[job["id"]]
        if cut == "uncertain":
            with files._folder("juniper", job["file"]["path"].split("/")[1], create=True) as folder:
                directory = type(folder)

            def unavailable(*args):
                raise OSError("interrupted before commit")

            monkeypatch.setattr(directory, "commit", unavailable)
        try:
            answer(engine, ask)
            assert ready.wait(5)
            if cut == "stopped":
                _stop(engine, sid, worker)
            params = setup(engine)
            params["_meta"]["alysis"]["owlProfile"]["approvalMode"] = "full"
            reply = load(engine, sid, params)
            (result,) = reply["_meta"]["alysis"]["owlWorkerResults"]
            assert worker.detached and result["message_id"] == worker.id
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while activity.workers and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not activity.workers and not activity.slots.heartbeat()
    assert not any(
        u.get("kind") in {"worker.done", "worker.failed", "worker.cancelled"}
        for u in engine.updates(sid)
    )
    calls = len(model.calls)
    with closing(_Engine(workspace, monkeypatch, model)) as again:
        for _ in range(2):
            assert load(again, sid, params)["_meta"]["alysis"]["owlWorkerResults"] == [result]
        assert len(model.calls) == calls and not any(u.get("worker") for u in again.updates(sid))
        events = again.agent._owl_activity.engine_sessions[sid].store.events_snapshot()
        assert sum(event["type"] == files.INTENT for event in events) == 1
        (saved,) = [
            event["payload"]
            for event in events
            if event["type"] == "owl_worker_event"
            and event["payload"]["kind"] in {"worker.done", "worker.failed", "worker.cancelled"}
        ]
        assert saved["kind"] == result["kind"]
        assert saved["worker"]["state"] == result["worker"]["state"]
        assert saved["message_id"] == worker.id and saved["sourceId"] == SOURCE
        assert "pending" not in saved
        if cut == "uncertain":
            assert saved["reason"] == "uncertain" and saved["code"] == "worker_failed"
            assert "artifact" not in saved and "text" not in saved and not path.exists()
        else:
            assert saved["artifact"] == result["artifact"] and saved["text"] == SUMMARY
            assert path.read_text(encoding="utf-8") == CONTENT and list(path.parent.iterdir()) == [
                path
            ]
