"""Private live status records: no content, waiting inference, or outcome changes."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from alysis_code.agent.llm_calls import _main_agent_chat
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.ide.health import capabilities_payload
from alysis_code.llm.types import LLMError


class FakeProvider:
    model = "test-model"

    def __init__(self, handle):
        self.handle = handle

    def chat(self, **kwargs):
        return self.handle(kwargs)


def _call(provider, notify, delta=None):
    return _main_agent_chat(
        client=provider,
        messages=[],
        tools=None,
        stream=delta is not None,
        on_text_delta=delta,
        on_request_phase=notify,
    )


def test_phases_bound_at_dispatch_and_only_first_emitted_text():
    live, retained = [], []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="test"),
        emit=retained.append,
        emit_provider_request_phase=live.append,
    ).with_job("job-real")
    notify = surface.bind_main_provider_request_phases()
    visible = []

    def delta(value):
        if value == "[filtered]":
            return False
        visible.append(value)
        return bool(value.strip())

    restarts = []
    delta.stream_restart = lambda: restarts.append(True)

    def fake(kwargs):
        assert [x["payload"]["phase"] for x in live] == ["started"]
        cb = kwargs["on_text_delta"]
        # Real providers may run callbacks on another thread.
        with ThreadPoolExecutor() as pool:
            for fragment in ("[filtered]", " ", "first", "continuation"):
                pool.submit(cb, fragment).result(timeout=5)
        cb.stream_restart()
        return "unchanged result"

    assert _call(FakeProvider(fake), notify, delta) == "unchanged result"
    assert visible == [" ", "first", "continuation"] and restarts == [True]
    assert [x["payload"]["phase"] for x in live] == [
        "started",
        "output_started",
        "settled",
    ]
    request_ids = {x["payload"]["request_id"] for x in live}
    assert len(request_ids) == 1
    assert {x["job_id"] for x in live} == {"job-real"}
    assert {x["session_id"] for x in live} == {"test"}
    assert all(set(x["payload"]) == {"version", "request_id", "phase"} for x in live)
    assert retained == []
    notify("output_started")  # late old-stream output cannot resurrect a request.
    assert len(live) == 3


@pytest.mark.parametrize("response", [{}, {"tool_calls": ["synthetic"]}])
def test_nonstream_tool_or_empty_response_closes_without_guess(response):
    phases = []
    assert _call(FakeProvider(lambda _: response), phases.append) == response
    assert phases == ["started", "settled"]


@pytest.mark.parametrize("exc", [LLMError("provider failed"), KeyboardInterrupt()])
def test_failure_or_cancellation_preserves_exception_and_settles(exc):
    phases = []

    def fail(_):
        raise exc

    with pytest.raises(type(exc)) as error:
        _call(FakeProvider(fail), phases.append)
    assert error.value is exc
    assert phases == ["started", "settled"]


def test_opt_in_and_active_job_required():
    predicates = capabilities_payload()
    assert "provider_request_phase" in predicates["events"]
    assert predicates["features"]["provider_request_phase"]["version"] == 1
    assert predicates["features"]["provider_request_phase"]["replayed"] is False
    bare = ProtocolEventSurface(context=EventContext(session_id="test"), emit=lambda _: None)
    assert bare.with_job("unsubscribed").bind_main_provider_request_phases() is None
    enabled_idle = ProtocolEventSurface(
        context=EventContext(session_id="test"),
        emit=lambda _: None,
        emit_provider_request_phase=lambda _: None,
    )
    assert enabled_idle.bind_main_provider_request_phases() is None


def test_telemetry_transport_failure_does_not_change_provider_result():
    def failed_pipe(_):
        raise BrokenPipeError

    assert _call(FakeProvider(lambda _: "still delivered"), failed_pipe) == "still delivered"


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("chat_only", [False, True])
def test_main_turn_projects_only_root_request_not_other_calls(tmp_path, nested, chat_only):
    from alysis_code.agent_loop import create_session
    from alysis_code.config import AppConfig
    from alysis_code.llm.types import LLMResponse

    live, retained = [], []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="test"),
        emit=retained.append,
        emit_provider_request_phase=live.append,
    ).with_job("job-real")

    def provider(kwargs):
        kwargs["on_text_delta"]("Ready. " * 120)
        return LLMResponse(content="Ready. " * 120, tool_calls=[], raw={})

    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=tmp_path,
        mode="review",
        yes=True,
        max_steps=6,
        no_log=False,
        api_key_override="synthetic",
        surface=surface,
        session_log_dir_override=tmp_path / "sessions",
        verification_enabled=False,
        subagent_depth=int(nested),
    )
    session.client = FakeProvider(provider)
    session.stream = True
    try:
        assert session.run_turn("Say Ready.", chat_only=chat_only) == 0
    finally:
        session.close()
    assert [x["payload"]["phase"] for x in live] == (
        [] if nested else ["started", "output_started", "settled"]
    )
    assert any(e["type"] == "message_delta" for e in retained)


def test_opt_in_bridge_never_replays_or_delivers_old_job(tmp_path, monkeypatch):
    import io
    import json
    from types import SimpleNamespace

    from alysis_code.config import AppConfig
    from alysis_code.ide import stdio_bridge as sb
    from alysis_code.ide.prompt_queue import DurablePromptQueue
    from alysis_code.ide.protocol import ProtocolRequest

    monkeypatch.setattr(sb, "load_config", lambda: AppConfig(model="test-model"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    output = io.StringIO()
    bridge = sb.StdioBridge(
        stdout=output,
        prompt_queue=DurablePromptQueue(tmp_path / "queue.sqlite3"),
        create_session_fn=lambda **_: SimpleNamespace(close=lambda: None),
    )
    params = {
        "workspace": str(tmp_path),
        "session_id": "phase-live",
        "mode": "readonly",
    }
    request = ProtocolRequest(
        id="create",
        method="session.create",
        params={**params, "provider_request_phase_version": 1},
        protocol_version="1",
    )
    result = bridge._session_create(request)
    assert result["provider_request_phase_version"] == 1
    session = bridge._sessions["phase-live"]
    job = sb.BridgeJob(
        job_id="A", session_id=session.session_id, created_at="now", status="running"
    )
    session.active_job = job
    notify = session.surface.with_job("A").bind_main_provider_request_phases()
    assert notify is not None
    notify("started")
    job.cancellation_event.set()
    notify("output_started")  # late delta suppressed after cancellation.
    notify("settled")
    other = session.surface.bind_main_provider_request_phases()
    assert other is not None
    session.active_job = sb.BridgeJob(
        job_id="B",
        session_id=session.session_id,
        created_at="now",
        status="running",
    )
    other("started")
    phases = [
        e["payload"]["phase"]
        for line in output.getvalue().splitlines()
        if (e := json.loads(line)).get("type") == "provider_request_phase"
    ]
    assert phases == ["started", "settled"]
    replay = bridge._session_get_events(
        ProtocolRequest(
            id="get",
            method="session.getEvents",
            params={"session_id": session.session_id},
            protocol_version="1",
        )
    )
    assert all(e["type"] != "provider_request_phase" for e in replay["events"])
