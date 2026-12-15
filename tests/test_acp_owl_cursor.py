"""Owned Owl cursors across real ACP loads with isolated logs and offline models."""

import json
from contextlib import closing

import pytest

from alysis_code import session_store
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import load, setup
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_resume_continuity import _request_for
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from tests.test_ide_stdio_bridge import _wait_for_job_workers


@pytest.fixture(autouse=True)
def local_owner(monkeypatch):
    monkeypatch.setattr(session_store, "local_session_owner", lambda: "fixture-local")


def refused(host, sid, params):
    reply = host.answer(host.request("session/load", {**params, "sessionId": sid}))
    assert reply.get("error", {}).get("code") == -32002
    assert "result" not in reply
    assert not host.updates(sid)
    assert sid not in host.agent._sessions


def test_cursor_scope_before_snapshot_or_replay_and_after_title_change(workspace, monkeypatch):
    decision = "Κράτησε τη δεύτερη επιλογή."
    with closing(_Engine(workspace, monkeypatch, _Model("Σύμφωνοι."))) as first:
        sid = first.call("session/new", setup(first))["sessionId"]
        first.call("session/prompt", _owl_prompt(sid, "start", decision))
        _wait_for_job_workers(first.agent._bridge, timeout=5)
        session = first.agent._bridge._sessions[sid].agent_session
        path = session.store.path
        compactor = session.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient(
            [_summary(decisions=[decision]) for _ in range(2)]
        )
        for index in range(2):
            _append_turns(session, count=14, prefix=f"fold-{index}")
            folded, changed = compactor.compact_now(
                messages=session.messages, tool_list=session.tool_list, main_model="test-model"
            )
            assert changed
            session.messages[:] = folded
        assert compactor.compactor_client.calls == 2

    before = path.read_bytes()
    model = _Model("OK")
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        other = setup(second)
        other["_meta"]["alysis"]["owlProfile"]["owlId"] = "spruce"
        refused(second, sid, other)
        refused(second, sid, second.setup(""))
        refused(second, sid, {**second.setup(""), "_meta": {"alysis": {"owlId": "juniper"}}})
        sibling = workspace / "other"
        sibling.mkdir()
        refused(second, sid, {**setup(second), "cwd": str(sibling)})
        assert path.read_bytes() == before and not model.requests

        params = setup(second)
        params["_meta"]["alysis"].update(owlId="juniper")
        params["_meta"]["alysis"]["owlProfile"].update(title="Apis", userName="Νέο όνομα")
        load(second, sid, params)
        second.call("session/prompt", _owl_prompt(sid, "continue", "Συνέχισε."))
        request = _request_for(model, "Συνέχισε.")
        assert decision in str(request) and "acp_scope" not in str(request)

        # A host withdrawal rotates the cursor; the old log still exists.
        fresh = second.call("session/new", params)["sessionId"]
        assert fresh != sid
        second.call("session/prompt", _owl_prompt(fresh, "fresh", "Αρχή."))
        assert decision not in str(_request_for(model, "Αρχή."))


@pytest.mark.parametrize("bad", ["legacy", "unknown", "owner", "missing_owner", "session_id"])
def test_cursor_cannot_adopt_unverified_log(workspace, monkeypatch, bad):
    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as first:
        sid = first.call("session/new", setup(first))["sessionId"]
        directory = first.agent._bridge._sessions[sid].agent_session.store.path.parent
    original = next(
        row
        for row in session_store.read_session_events(directory / f"{sid}.jsonl")
        if row["type"] == "session_start"
    )
    cursor = "acp-" + "7" * 32
    start = {**original, "session_id": cursor}
    valid = json.dumps(start)
    if bad == "legacy":
        start["payload"]["session_source_metadata"] = {}
    elif bad == "unknown":
        start["payload"]["session_source_metadata"] = {"acp_scope": "?"}
    elif bad == "session_id":
        start["session_id"] = sid
    else:
        start["owner"] = "wrong-local-stamp" if bad == "owner" else None
    # A later session_start cannot repair a missing or foreign original binding.
    path = directory / f"{cursor}.jsonl"
    content = "\n".join([json.dumps(start), valid, ""])
    with path.open("x") as stream:
        stream.write(content)
    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as host:
        refused(host, cursor, setup(host))
        refused(host, cursor, host.setup(""))
        assert path.read_text() == content


def test_cursor_keeps_id_only_owl_and_plain_acp_distinct(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as first:
        params = first.setup("")
        params["_meta"]["alysis"]["owlId"] = "juniper"
        older = first.call("session/new", params)["sessionId"]
        plain = first.call("session/new", first.setup(""))["sessionId"]
    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as host:
        refused(host, older, host.setup(""))
        refused(host, plain, setup(host))
        load(host, older, params)
        load(host, plain, host.setup(""))


def test_cursor_clear_keeps_scope_but_drops_old_worker_and_messages(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as first:
        sid = first.call("session/new", setup(first))["sessionId"]
        store = first.agent._bridge._sessions[sid].agent_session.store
        store.append("user_message", {"content": "before-clear"})
        store.append(
            "owl_worker_event",
            {
                "kind": "worker.started",
                "worker": {
                    "id": "stale",
                    "owl_id": "juniper",
                    "conversation_id": sid,
                    "state": "running",
                    "brief": "before-clear",
                },
            },
        )
        store.append("conversation_cleared", {})
        store.append("user_message", {"content": "after-clear"})

    model = _Model("OK")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        other = setup(host)
        other["_meta"]["alysis"]["owlProfile"]["owlId"] = "spruce"
        refused(host, sid, other)
        load(host, sid, setup(host))
        assert not host.updates(sid)
        host.call("session/prompt", _owl_prompt(sid, "now", "Ναι."))
        request = _request_for(model, "Ναι.")
        assert "before-clear" not in str(request)
        assert "after-clear" in str(request)
