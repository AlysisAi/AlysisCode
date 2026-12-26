"""Time spent waiting on an approval prompt was billed to the tool.

`Delete File (39.8s)` where the delete took milliseconds and ~39s was the human
deciding. The turn loop now snapshots the surface's cumulative approval-wait
around each tool call: ``ToolEndEvent.elapsed_ms`` is the tool's ACTIVE
runtime and ``approval_wait_ms`` carries the wait for separate disclosure
("(94ms · approval 39.7s)").
"""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent.turn import core as turn_core
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.execution_deadline import ExecutionDeadline
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.surface import ApprovalDecision, ApprovalRequest
from alysis_code.surface.noop_surface import NoopSurface


class _FakeClient:
    model = "test-model"
    temperature = 0.2

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = responses
        self.calls = 0

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool = False,
        on_text_delta=None,  # type: ignore[no-untyped-def]
        temperature: float | None = None,
    ) -> LLMResponse:
        _ = messages, tools, stream, on_text_delta, temperature
        response = self._responses[self.calls]
        self.calls += 1
        return response


class _Clock:
    """Time passes only where a test says so, whatever the machine is doing."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _WaitingSurface(NoopSurface):
    """Approves after a wait, accounted the way the interactive surfaces do
    (TuiSurface / RichSurface both keep approval_wait_ms_total)."""

    def __init__(self, clock: _Clock, waits: list[float]) -> None:
        self._clock = clock
        self._waits = iter(waits)
        self.approval_wait_ms_total = 0
        self.approvals: list[ApprovalRequest] = []
        self.tool_end_events: list[Any] = []

    def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.approvals.append(request)
        wait_seconds = next(self._waits)
        self._clock.now += wait_seconds
        self.approval_wait_ms_total += int(wait_seconds * 1000)
        return ApprovalDecision(allow=True)

    def on_tool_end(self, event: Any) -> None:
        self.tool_end_events.append(event)


def _write_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    waits: dict[str, float],
    write_seconds: float,
    run_seconds: float | None = None,
) -> tuple[_WaitingSurface, ExecutionDeadline]:
    """Write each file in a call of its own that first waits for the person, on the test's clock."""
    # Independent of OS worker availability/startup.
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    clock = _Clock()
    monkeypatch.setattr(turn_core, "perf_counter", clock)
    surface = _WaitingSurface(clock, list(waits.values()))
    deadline = ExecutionDeadline.from_duration(run_seconds, clock=clock)
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="f7-approval-wait",
        surface=surface,
        execution_deadline=deadline,
    )
    write = session.tools["fs_write"]

    def timed_write(arguments: dict[str, Any]) -> Any:
        result = write.run(arguments)
        clock.now += write_seconds
        return result

    session.tools["fs_write"] = replace(write, run=timed_write)
    responses = [
        LLMResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"tc-{name}",
                    name="fs_write",
                    arguments={"path": name, "content": "hello\n"},
                )
            ],
            raw={},
        )
        for name in waits
    ]
    responses.append(LLMResponse(content="Wrote them.", tool_calls=[], raw={}))
    session.client = _FakeClient(responses)  # type: ignore[assignment]
    try:
        session.run_turn("write hello to " + ", ".join(waits))
    finally:
        session.close()
    return surface, deadline


def test_tool_elapsed_excludes_approval_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    surface, _ = _write_files(tmp_path, monkeypatch, waits={"note.txt": 39.75}, write_seconds=0.25)

    assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "hello\n"
    assert [request.kind for request in surface.approvals] == ["fs_write"]
    (event,) = [event for event in surface.tool_end_events if event.name == "fs_write"]
    assert event.approval_wait_ms == surface.approval_wait_ms_total == 39750
    assert event.elapsed_ms == 250


def test_a_slow_approval_does_not_make_the_next_write_look_too_long_for_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The person takes 250 s over the first write, which leaves about 150 s of the run. Another
    # write takes a moment, so it still fits.
    surface, deadline = _write_files(
        tmp_path,
        monkeypatch,
        waits={"one.txt": 250.0, "two.txt": 1.0},
        write_seconds=0.25,
        run_seconds=400.0,
    )

    assert [event.status for event in surface.tool_end_events] == ["done", "done"]
    assert (tmp_path / "two.txt").is_file()
    assert deadline.estimated_duration_seconds("mutation_tool") == 0.25


def test_tui_surface_accumulates_approval_wait() -> None:
    from alysis_code.cli_impl.tui.surface import TuiSurface
    from alysis_code.cli_impl.tui.transcript import TuiTranscript

    def _slow_ui(request: ApprovalRequest) -> ApprovalDecision:
        time.sleep(0.12)
        return ApprovalDecision(allow=True)

    surface = TuiSurface(TuiTranscript(), request_approval_ui=_slow_ui)
    request = ApprovalRequest(kind="fs_write", reason="r", preview="p", files=["x.txt"])

    decision = surface.request_approval(request)

    assert decision.allow is True
    assert surface.approval_wait_ms_total >= 100
