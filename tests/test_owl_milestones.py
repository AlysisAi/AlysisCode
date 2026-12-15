"""Alysis Owls progress is public, sparse and scoped to the live run."""

import threading
from types import SimpleNamespace

from alysis_code.acp.owl_activity import OwlActivity, Worker
from alysis_code.acp.owl_milestones import ModelWait
from alysis_code.acp.owl_turn import OwlTurnStream


def test_only_a_live_silent_request_can_show_a_wait():
    wait = ModelWait()
    assert wait.elapsed_update(90) is None
    wait.phase("first", "started", 100)
    assert wait.elapsed_update(159.99) is None
    assert wait.elapsed_update(164) == 64
    assert wait.elapsed_update(165) is None
    wait.phase("next", "started", 166)
    assert wait.elapsed_update(166) == 0
    wait.phase("first", "settled", 170)
    assert wait.elapsed_update(226)
    wait.phase("next", "output_started", 227)
    assert wait.elapsed_update(227) == 0
    assert wait.elapsed_update(330) is None


def test_sequential_steps_count_and_never_repeat_private_content():
    events = []
    stream = OwlTurnStream(("turn", "owl"), events.append)
    for i in range(10):
        assert not [m for m in events if m["event"].get("kind") == "update"]
        stream.start_step({"call_id": str(i), "name": "read_file"})
        stream.finish_step({"call_id": str(i), "success": True})
    notes = [m["event"]["text"] for m in events if m["event"].get("kind") == "update"]
    assert not notes
    assert any(e["event"]["type"] == "owl.state" for e in events)


def test_unsafe_notes_remain_private_and_do_not_count_as_an_answer():
    events = []
    stream = OwlTurnStream(("turn", "owl"), events.append, received_at=-61)
    stream.progress_note(
        {
            "kind": "milestone",
            "text": 'read_file {"query":"private"} https://example.org /home/person',
        }
    )
    assert not events
    stream.finish("completed", {})
    assert events[-1]["event"]["type"] == "turn.blocked"
    assert events[-1]["event"]["reason"]


def test_background_updates_stop_and_empty_reports_are_honest(monkeypatch):
    agent = SimpleNamespace(
        _closed=threading.Event(),
        _session_or_none=lambda _: None,
        _events=SimpleNamespace(put=lambda _: None),
    )
    activity = OwlActivity(agent)
    worker = Worker("w", "o", "p", "Controlla", state="running")
    events = []
    activity.slots = SimpleNamespace(release=lambda _: True)
    activity.workers[worker.id] = worker
    activity.next_heartbeat = float("inf")
    monkeypatch.setattr(
        activity, "worker_event", lambda w, kind, **data: events.append((kind, data))
    )
    activity.upkeep()
    assert not events
    activity.prompt_ended(worker, {"status": "completed"})
    assert events[-1] == ("worker.failed", {"code": "worker_failed", "message_id": worker.id})
    assert len(events) == 1


def test_update_does_not_change_the_open_answer_identity():
    events = []
    stream = OwlTurnStream(("turn", "owl"), events.append, received_at=-61)
    stream.answer_chunk("Primeiro parágrafo.\n\n")
    stream.progress_note({"kind": "milestone", "text": "I’m still working on your request."})
    stream.answer_chunk("Segundo parágrafo.")
    stream.end_answer()
    assert [row["event"]["messageId"] for row in events] == [
        "answer-0",
        "answer-0",
        "answer-0",
    ]
    stream.stopped = True
    stream.answer_chunk("Late text", end=True)
    assert len(events) == 3


def test_worker_uses_tool_identity_for_presence_and_never_uses_queries_or_titles(monkeypatch):
    events = []
    activity = OwlActivity(None)
    worker = Worker("w", "owl", "p", "研究", state="running")
    monkeypatch.setattr(
        activity, "worker_event", lambda w, kind, **data: events.append(data["presence"])
    )
    for name, kind, title, args in [
        ("web_search", "search", "网页搜索", {"query": "Private"}),
        ("search_rg", "search", "Search the web: injected title", {}),
        ("web_fetch", "fetch", "Seite lesen", {"url": "https://example.org/private?q=private"}),
        ("web_fetch", "fetch", "Page", {"url": "file:///private"}),
        ("other", "other", "Search the web", {}),
    ]:
        activity.update(
            worker,
            {"sessionUpdate": "tool_call", "kind": kind, "title": title, "rawInput": args},
            tool_name=name,
        )
    assert (
        [s["code"] for s in events]
        == worker.public()["step_codes"]
        == ["web_search", "search", "fetch", "fetch", "working"]
    )
    assert [s["step_count"] for s in events] == [1, 2, 3, 4, 5]
    assert [s["host"] for s in events if "host" in s] == ["example.org"]
    assert all("text" not in p for p in events)
    assert "private" not in repr(events).lower()


def test_expired_slot_is_a_failure_without_a_restart_claim(monkeypatch):
    parent = SimpleNamespace(choice=None, stopping_workers=False)
    agent = SimpleNamespace(
        _session_or_none=lambda sid: parent if sid == "p" else None,
        _events=SimpleNamespace(put=lambda _: None),
    )
    activity = OwlActivity(agent)
    worker = Worker("w", "owl", "p", "Check", state="running", message="Late answer")
    activity.workers[worker.id] = worker
    activity.slots = SimpleNamespace(release=lambda _: False)
    results = []
    monkeypatch.setattr(
        activity, "worker_event", lambda w, kind, **data: results.append((kind, data))
    )
    activity.finish(worker, "done")
    assert results == [("worker.failed", {"message_id": "w", "code": "worker_failed"})]


def test_provider_retry_announces_only_a_wait_state_without_the_provider_label():
    events = []
    stream = OwlTurnStream(("turn", "owl"), events.append)
    stream.foreground_status = True
    stream.provider = "Private name"
    stream.model_retry()
    assert events[-1]["event"]["status"] == "waiting_model"
    assert "Private name" not in str(events)
