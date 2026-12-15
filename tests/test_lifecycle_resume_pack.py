"""Offline regressions for the history a new engine or reconnected host receives."""

import hashlib
import io
import json
import multiprocessing
import os

import pytest
from lifecycle_offline import lifecycle_offline as lifecycle_offline
from test_acp_session_load import _Engine, _Model
from test_acp_session_load import workspace as _workspace_fixture
from test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from test_document_operations import tools_for
from test_ide_stdio_bridge import _send_bridge_request, _wait_for_job_workers
from test_session_reopen import _Client, _session

from alysis_code.agent.tools_assembly import ToolDef
from alysis_code.budget_policy import STOP_REASON_RUN_BUDGET_EXHAUSTED
from alysis_code.cancellation import CooperativeCancellationError, InteractiveCancellationToken
from alysis_code.ide.stdio_bridge import StdioBridge
from alysis_code.internal_artifacts import message_is_internal
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.run_outcome import task_outcome_record
from alysis_code.session_reopen import reopen_session
from alysis_code.session_store import read_session_events

acp_workspace = _workspace_fixture

CONSTRAINT = "Keep the Λ-742 column private."


def _history():
    yield "user_message", {"content": CONSTRAINT}
    yield (
        "assistant_message",
        {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "ledger-1",
                        "type": "function",
                        "function": {"name": "noop_probe", "arguments": "{}"},
                    }
                ],
            }
        },
    )
    yield "tool_result", {"tool_call_id": "ledger-1", "result": {"ok": True}}
    for i in range(249):
        yield "assistant_message", {"content": f"answer {i}"}
        yield "user_message", {"content": f"question {i}"}


def _bridge_call(bridge, output, method, **params):
    reply = _send_bridge_request(bridge, output, method, params)
    assert reply["ok"], reply
    return reply["result"]


class LostConstraint(AssertionError):
    pass


class OrphanResult(AssertionError):
    pass


def _check_resumed_request(model, *, check_constraint=True):
    # Ignore auxiliary classifier requests, which do not carry session history.
    requests = [r for r in model.requests if any(m.get("content") == "Continue." for m in r)]
    assert requests
    request = requests[0]
    assert any(m.get("content") == "question 248" for m in request)
    ids = set()
    for message in request:
        if message["role"] == "assistant":
            ids.update(call["id"] for call in message.get("tool_calls", []))
        if message["role"] == "tool":
            if message["tool_call_id"] not in ids:
                raise OrphanResult(message["tool_call_id"])
            ids.remove(message["tool_call_id"])
    assert not ids
    if check_constraint and not any(m.get("content") == CONSTRAINT for m in request):
        raise LostConstraint(CONSTRAINT)


@pytest.mark.parametrize(
    ("limit", "full_history"),
    [
        pytest.param(500, False, id="app-cold-resume"),
        pytest.param(500, True, id="app-reconstructed-controls"),
        pytest.param(499, False),
    ],
)
def test_lc02_desktop_resume_501(acp_workspace, monkeypatch, limit, full_history):
    model = _Model("Acknowledged.")
    monkeypatch.setattr("alysis_code.agent.session._make_session_llm_client", lambda **_: model)
    seed = _session(acp_workspace, "retained", model)
    try:
        for kind, payload in _history():
            seed.store.append(kind, payload)
    finally:
        seed.close()
    output = io.StringIO()
    bridge = StdioBridge(stdout=output)
    try:
        session_id = _bridge_call(
            bridge,
            output,
            "session.create",
            workspace=str(acp_workspace),
            mode="readonly",
            session_dir=str(acp_workspace / "sessions"),
            **({"session_id": "retained"} if full_history else {}),
        )["session_id"]
        resumed = _bridge_call(
            bridge,
            output,
            "session.resume",
            session_id=session_id,
            target_session_id="retained",
            max_messages=limit,
            emit_history=False,
            **({"full_history": True, "persist": False} if full_history else {}),
        )
        assert resumed["history_count_total"] == 501
        assert resumed["history_count"] == (501 if full_history else limit)
        _bridge_call(bridge, output, "chat.send", session_id=session_id, message="Continue.")
        _wait_for_job_workers(bridge)
        _check_resumed_request(model, check_constraint=full_history)
    finally:
        bridge.close()


def test_lc02_acp_session_load_501(acp_workspace, monkeypatch):
    first = _Engine(acp_workspace, monkeypatch, _Model("Unused."))
    try:
        session_id = first.call("session/new", first.setup("Remember constraints."))["sessionId"]
    finally:
        first.close()
    (log,) = acp_workspace.parent.rglob(f"{session_id}.jsonl")
    with log.open("a", encoding="utf-8") as handle:
        for kind, payload in _history():
            print(json.dumps({"type": kind, "payload": payload}), file=handle)
    model = _Model("Acknowledged.")
    second = _Engine(acp_workspace, monkeypatch, model)
    try:
        second.call(
            "session/load", {"sessionId": session_id, **second.setup("Remember constraints.")}
        )
        assert any(
            u.get("content", {}).get("text") == CONSTRAINT for u in second.updates(session_id)
        )
        second.ask(session_id, "Continue.")
        _check_resumed_request(model)
    finally:
        second.close()


def test_lc03_cancelled_stop_report_after_reopen(tmp_path):
    class BudgetStopClient(_Client):
        def chat(self, **kwargs):
            raise CooperativeCancellationError(STOP_REASON_RUN_BUDGET_EXHAUSTED)

    first = _session(tmp_path, "stopped", BudgetStopClient("test-model", ""))
    token = InteractiveCancellationToken()
    reports = []

    def cancel_on_report(text):
        # The user presses Stop while the engine is delivering its local report.
        reports.append(text)
        token.cancel()

    first.surface.on_assistant_message_done = cancel_on_report
    try:
        first.run_turn("Do the work.", cancellation_token=token)
        assert token.is_cancelled
        (report,) = reports
        assert report
    finally:
        first.close()
    client = _Client("test-model", "Acknowledged.")
    second = _session(tmp_path, "stopped", client)
    try:
        reopened = reopen_session(second)
        prior = [
            e["payload"]
            for e in read_session_events(second.store.path)
            if e["type"] == "turn_outcome"
        ]
        assert prior[-1]["outcome"] == "cancelled"
        assert message_is_internal(reopened.transcript[-1])
        assert second.run_turn("What happened?") == 0
        assert all(m.get("content") != report for m in client.requests[-1])
    finally:
        second.close()


def test_lc04_inspect_replaced_xlsx_at_same_path(tmp_path):
    tool = tools_for(tmp_path)["document_operation"]
    path = tmp_path / "report.xlsx"
    for i, value in enumerate(("previous", "revised")):
        generation = tmp_path / f"generation-{i}.xlsx"
        spec = tmp_path / "workbook.json"
        spec.write_text(json.dumps({"sheets": [{"name": "Plan", "rows": [[value]]}]}))
        created = tool.run(
            {"action": "create", "format": "xlsx", "spec": spec.name, "output": generation.name}
        )
        assert created["status"] == "created"
        generation.replace(path)
        inspection = tool.run({"action": "inspect", "source": path.name})
        assert inspection["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        assert inspection["content"]["sheets"][0]["cells"][0]["value"] == value


def test_lc07_reconnected_host_gets_prior_verdict(acp_workspace, monkeypatch):
    from alysis_code.agent.session import AgentSession

    def verified_turn(session, _prompt, **kwargs):
        session.last_turn_outcome = task_outcome_record(
            exit_code=0,
            reason="completed",
            state={
                "completion_certificate": {"status": "SUFFICIENT"},
                "accepted_verification_evidence": [{"evidence_category": "USER_EXPLICIT"}],
                "acceptance_contract": {
                    "criteria": [
                        {
                            "id": "requested-check",
                            "enforcement": "HARD",
                            "required": True,
                            "required_for_finalization": True,
                            "status": "PASSED",
                        }
                    ]
                },
            },
        )
        return 0

    monkeypatch.setattr(AgentSession, "run_turn", verified_turn)
    monkeypatch.setattr(
        "alysis_code.agent.session._make_session_llm_client", lambda **_: _Model("Unused.")
    )
    output = io.StringIO()
    bridge = StdioBridge(stdout=output)
    try:
        session_id = _bridge_call(
            bridge, output, "session.create", workspace=str(acp_workspace), mode="readonly"
        )["session_id"]
        job = _bridge_call(bridge, output, "chat.send", session_id=session_id, message="Check.")
        _wait_for_job_workers(bridge)
        before = _bridge_call(bridge, output, "job.status", job_id=job["job_id"])
        assert before["result"]["task_outcome"]["outcome"] == "verified_success"
        # A new subscriber has only the session id, and starts at the beginning of replay.
        replay = _bridge_call(bridge, output, "session.getEvents", session_id=session_id)
        assert any(
            e["type"] == "activity_update" and e["payload"].get("status") == "succeeded"
            for e in replay["events"]
        )
        recovered = _bridge_call(bridge, output, "session.status", session_id=session_id)
        assert recovered["last_job"]["result"]["task_outcome"] == before["result"]["task_outcome"]
    finally:
        bridge.close()


def _register_effect(session, root):
    def add_mark(_args):
        with (root / "marks").open("a") as handle:
            print("ran", file=handle)
        return {"ok": True}

    session.tools["add_mark"] = ToolDef(
        name="add_mark",
        description="Append a mark.",
        parameters={"type": "object", "properties": {}},
        run=add_mark,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]


def _crash_after_effect(root):
    class CrashClient(_Client):
        def chat(self, **kwargs):
            if self.requests:
                os._exit(73)
            self.requests.append(kwargs["messages"])
            return LLMResponse(
                content="", tool_calls=[ToolCall(id="one", name="add_mark", arguments={})], raw={}
            )

    from alysis_code import token_budget

    token_budget._token_encoder = lambda: None  # subprocess has fresh module state
    session = _session(root, "interrupted", CrashClient("test-model", ""))
    _register_effect(session, root)
    session.run_turn("Add one mark.")


def test_lc10_process_restart_does_not_repeat_completed_effect(tmp_path):
    worker = multiprocessing.get_context("spawn").Process(
        target=_crash_after_effect, args=(tmp_path,)
    )
    worker.start()
    try:
        worker.join(20)
        assert worker.exitcode == 73
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join()
    marks = tmp_path / "marks"
    assert marks.read_text().splitlines() == ["ran"]
    client = _Client("test-model", "Acknowledged.")
    second = _session(tmp_path, "interrupted", client)
    _register_effect(second, tmp_path)
    try:
        reopen_session(second)
        assert second.run_turn("Continue from the last result.") == 0
        assert any(m.get("tool_call_id") == "one" for m in client.requests[-1])
        assert marks.read_text().splitlines() == ["ran"]
    finally:
        second.close()


class RawConstraintReplayed(AssertionError):
    pass


def _assert_summary_constraint(messages):
    from alysis_code.compaction.conversation_compactor import MEMORY_MARKER

    summaries = [
        json.loads(m["content"].split("\n", 1)[1])
        for m in messages
        if str(m.get("content", "")).startswith(MEMORY_MARKER)
    ]
    assert len(summaries) == 1 and CONSTRAINT in summaries[0]["constraints"]
    if any(m.get("role") == "user" and m.get("content") == CONSTRAINT for m in messages):
        raise RawConstraintReplayed("Resume also replayed the original standalone constraint.")


@pytest.mark.parametrize(
    "ignore_snapshot", [False, True], ids=["reopen", "missing-snapshot-control"]
)
def test_lc12_early_constraint_survives_compaction_and_resume(
    tmp_path, monkeypatch, ignore_snapshot
):
    client = _Client("test-model", "Acknowledged.")
    first = _session(tmp_path, "compacted", client)
    try:
        assert first.run_turn(CONSTRAINT) == 0
        _append_turns(first, count=14, prefix="later")
        summary = _summary(decisions=[])
        summary["constraints"] = [CONSTRAINT]
        summarizer = _FakeCompactorClient([summary])
        compactor = first.conversation_compactor
        compactor.compactor_client = summarizer
        compacted, changed = compactor.compact_now(
            messages=first.messages, tool_list=first.tool_list, main_model=client.model
        )
        assert changed and summarizer.calls
        assert CONSTRAINT in json.dumps(summarizer.captured_payloads, ensure_ascii=False)
        assert not any(m.get("content") == CONSTRAINT for m in compacted)
        _assert_summary_constraint(compacted)
    finally:
        first.close()
    if ignore_snapshot:

        def without_snapshot(path):
            return (
                e for e in read_session_events(path) if e["type"] != "conversation_summary_updated"
            )

        monkeypatch.setattr("alysis_code.session_reopen.read_session_events", without_snapshot)
    second = _session(tmp_path, "compacted", client)
    try:
        reopen_session(second)
        assert second.run_turn("Continue.") == 0
        if ignore_snapshot:
            with pytest.raises(RawConstraintReplayed):
                _assert_summary_constraint(client.requests[-1])
        else:
            _assert_summary_constraint(client.requests[-1])
    finally:
        second.close()
