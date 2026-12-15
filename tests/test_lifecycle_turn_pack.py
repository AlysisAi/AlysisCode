"""Offline regression cases for lifecycle events visible to callers."""

import io
import threading
from contextlib import closing

import pytest
from lifecycle_offline import lifecycle_offline as lifecycle_offline
from test_ide_steer_bridge import configured_workspace as configured_workspace
from test_subagent_mode_parity import ScriptedClient

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.surface import ApprovalDecision, NoopSurface


def reply(text):
    return LLMResponse(content=text, tool_calls=[], raw={})


def call(name, arguments, call_id="c1"):
    return LLMResponse(
        content="", tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)], raw={}
    )


def session_for(root, client, surface, *, mode="fullaccess", steps=8):
    session = create_session(
        cfg=AppConfig(
            model=client.model,
            stream=False,
            routing_mode="code_only",
            skills_enabled=False,
            extra_fields={"shell_sandbox": {"mode": "off"}},
        ),
        root=root,
        mode=mode,
        yes=False,
        max_steps=steps,
        no_log=False,
        api_key_override="offline",
        session_log_dir_override=root / "sessions",
        surface=surface,
        verification_enabled=False,
        enable_conversation_summarization=False,
    )
    session.client = client
    return session


def test_lc01_shell_exit_seven(tmp_path, approved_local_checks):
    completed = []

    class Surface(NoopSurface):
        def emit_tool_call_completed(self, call_id, success, preview, **kwargs):
            completed.append((call_id, success))

    client = ScriptedClient([call("shell_run", {"cmd": "exit 7"}), reply("Observed.")])
    with closing(session_for(tmp_path, client, Surface())) as session:
        session.run_turn("Run exit 7 and report the status.")
        (result,) = [e["payload"] for e in session.store._events if e["type"] == "tool_result"]
    assert result["result"]["exit_code"] == 7
    assert completed == [("c1", True)]


def test_lc05_steered_correction_reaches_provider_after_compaction(tmp_path):
    from test_compaction_single_path import _compact, _session, _step

    from alysis_code.agent.steering import steer_inbox_for

    correction = "Διόρθωση: κράτησε το αρχείο σε UTF-8."
    # Exercise the initial no-chunk warning even with the smaller Linux tool
    # schemas. The later manual compaction must still preserve the correction.
    with closing(_session(tmp_path, "chat", trigger_ratio=0.20)) as session:

        def steer(index):
            if index == 1:
                steer_inbox_for(session, create=True).send(correction)

        client = ScriptedClient([call("fs_list", {"path": "."}), reply("Read.")], on_call=steer)
        session.client = client
        session.run_turn("Inspect this directory.")
        assert correction in str(client.requests[-1])
        for i in range(40):
            session.messages.extend(_step(i))
        compacted, changed = _compact(session, "manual")
        assert changed
        session.messages = compacted
        session.client = ScriptedClient([reply("Acknowledged.")])
        session.run_turn("Continue.")
        assert correction in str(session.client.requests[-1])


class MisroutedCorrection(AssertionError):
    pass


class AcceptedAfterCancel(AssertionError):
    pass


@pytest.mark.xfail(
    strict=True,
    raises=AcceptedAfterCancel,
    reason="LC-06: cancelling job still acknowledges new steering",
)
def test_lc06_reject_steering_during_cancellation(tmp_path):
    from test_ide_qualified_cancel import harness, job

    from alysis_code.ide.protocol import ProtocolError, ProtocolRequest

    bridge, session, _, cancel, _ = harness(tmp_path)
    with closing(bridge):
        old = job(bridge, session, "first")
        assert cancel(job_id=old.job_id, reason="superseded")["status"] == "cancellation_requested"
        assert old.cancellation_event.is_set()
        request = ProtocolRequest(
            id="late",
            method="chat.steer",
            protocol_version="1",
            params={
                "session_id": session.session_id,
                "job_id": old.job_id,
                "message": "Correction for the first task.",
            },
        )
        try:
            result = bridge._chat_steer(request)
        except ProtocolError:
            return
        if result.get("accepted"):
            raise AcceptedAfterCancel(
                f"Job {result['job_id']} acknowledged steering after cancellation."
            )


@pytest.mark.parametrize(
    "timing",
    [
        "cancelling",
        pytest.param(
            "replaced",
            marks=pytest.mark.xfail(
                strict=True,
                raises=MisroutedCorrection,
                reason="LC-06: a stale job-qualified correction reaches the replacement model request",
            ),
        ),
    ],
)
def test_lc06_next_job_delivery(configured_workspace, tmp_path, timing):
    from test_ide_stdio_bridge import _send_bridge_request, _wait_for_job_workers
    from test_ide_steer_bridge import _bridge

    note = "Corrección exclusiva para la primera tarea."
    current_note = "Aplicar solo a la segunda tarea."
    arrived = [threading.Event(), threading.Event()]
    released = [threading.Event(), threading.Event()]

    def pause(index):
        if index <= 2:
            arrived[index - 1].set()
            assert released[index - 1].wait(6)

    client = ScriptedClient(
        [reply("First."), call("fs_list", {"path": "."}), reply("Second.")], on_call=pause
    )
    output = io.StringIO()
    session = session_for(configured_workspace, client, NoopSurface())
    with closing(_bridge(output, tmp_path, session, configured_workspace)) as bridge:

        def send(method, **params):
            return _send_bridge_request(
                bridge, output, method, {"session_id": "steer-session", **params}
            )

        def steer(job_id):
            return send("chat.steer", job_id=job_id, message=note)

        try:
            old = send("chat.send", message="First task.")["result"]["job_id"]
            assert arrived[0].wait(5)
            assert (
                send("session.cancel", job_id=old)["result"]["status"] == "cancellation_requested"
            )
            if timing == "cancelling":
                steer(old)
            released[0].set()
            _wait_for_job_workers(bridge, timeout=6)
            new = send("chat.send", message="Second task.")["result"]["job_id"]
            assert new != old and arrived[1].wait(5)
            if timing == "replaced":
                steer(old)
            assert send("chat.steer", job_id=new, message=current_note)["result"]["accepted"]
            released[1].set()
            _wait_for_job_workers(bridge, timeout=6)
            assert send("job.status", job_id=new)["result"]["status"] == "completed"
        finally:
            for gate in released:
                gate.set()

    assert len(client.requests) == 3
    second_requests = client.requests[1:]
    assert all(any(m.get("content") == "Second task." for m in req) for req in second_requests)
    assert any(current_note in str(m.get("content", "")) for m in second_requests[-1])
    if any(note in str(m.get("content", "")) for req in second_requests for m in req):
        raise MisroutedCorrection(
            "The replacement provider received a correction addressed to the cancelled job."
        )


def test_lc08_continuation_emits_one_final_reply(tmp_path):
    ends = []

    class Surface(NoopSurface):
        def emit_message_end(self, text="", **kwargs):
            ends.append(text)

    (tmp_path / "sample").write_text("observed")
    client = ScriptedClient(
        [reply("Ready."), call("fs_read", {"path": "sample"}), reply("Observed.")]
    )
    with closing(session_for(tmp_path, client, Surface())) as session:
        assert session.run_turn("Wait for my next instruction.") == 0
        ends.clear()
        assert session.run_turn("Continue. Read sample.") == 0
    assert len(client.requests) == 3
    assert ends == ["Observed."]


def test_lc09_deny_then_grant_runs_once(tmp_path):
    target = tmp_path / "count"
    requests = []

    class Surface(NoopSurface):
        host_managed_approvals = True

        def request_approval(self, request):
            assert not target.exists()
            requests.append(request.kind)
            return ApprovalDecision(allow=len(requests) == 2)

    args = {"cmd": "printf x >> count"}
    client = ScriptedClient(
        [call("shell_run", args), call("shell_run", args, "retry"), reply("Finished.")]
    )
    with closing(session_for(tmp_path, client, Surface(), mode="review")) as session:
        session.run_turn("Append x to count.")
        assert requests == ["shell_run"]
        assert not target.exists()
        session.run_turn("Try again, with approval.")
    assert requests == ["shell_run", "shell_run"]
    assert target.read_text() == "x"


class UnboundedObservation(AssertionError):
    pass


@pytest.mark.xfail(
    strict=True,
    raises=UnboundedObservation,
    reason="LC-11 executes 78 identical successful observations",
)
def test_lc11_stops_before_78_identical_successful_observations(tmp_path):
    from alysis_code.agent.tools_assembly import ToolDef

    observations = []

    def observe(args):
        observations.append(dict(args))
        return {"content": "unchanged", "is_error": False}

    tool = ToolDef(
        name="inspect_state",
        description="Inspect current state.",
        parameters={"type": "object"},
        run=observe,
        metadata={"tool_type": "mcp"},
    )
    client = ScriptedClient([call(tool.name, {}, str(i)) for i in range(78)] + [reply("Finished.")])
    with closing(session_for(tmp_path, client, NoopSurface(), steps=85)) as session:
        session.tools[tool.name] = tool
        session.tool_list.append(tool.as_openai_tool())
        session.run_turn("Inspect the current state and report it.")
    assert observations
    if len(observations) >= 78:
        raise UnboundedObservation(
            f"Executed {len(observations)} identical successful observations."
        )
