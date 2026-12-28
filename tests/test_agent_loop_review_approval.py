from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

import alysis_code.agent_loop as agent_loop_mod
from alysis_code.agent.errors import UNANSWERED_STEP, ApprovalDeclinedError
from alysis_code.agent.owl_outcome_check import OUTCOME_CHECK_INSTRUCTIONS
from alysis_code.agent.subagent_execution import _child_approval_stop
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.turn.core import (
    OWL_STEP_DECLINED,
    _approval_declined_final_text,
    _kept_file_names,
    _raise_if_helper_stopped_on_approval,
)
from alysis_code.agent_loop import AgentRuntimeError, build_tools, create_session
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.session_store import SessionStore, read_session_events
from alysis_code.surface import ApprovalDecision, ApprovalRequest
from alysis_code.surface.hidden_surface import HiddenApprovalSurface
from alysis_code.surface.noop_surface import NoopSurface


def _store(root: Path) -> SessionStore:
    return SessionStore(
        enabled=False,
        sessions_dir=root / "sessions",
        session_id="review-test",
        cwd=str(root),
        repo_root=str(root),
    )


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
        _ = tools, stream, on_text_delta, temperature
        if messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
            steps = json.loads(messages[1]["content"])["steps"]
            verdict = [{"id": s["id"], "claims_done": False, "sentence": None} for s in steps]
            return LLMResponse(content=json.dumps({"steps": verdict}), tool_calls=[], raw={})
        response = self._responses[self.calls]
        self.calls += 1
        return response


def test_review_mode_fs_write_requires_approval_and_does_not_write(tmp_path: Path) -> None:
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        surface=NoopSurface(),
        store=_store(tmp_path),
        mode="review",
        yes=False,
    )

    with pytest.raises(AgentRuntimeError, match="User declined: fs_write"):
        tools["fs_write"].run({"path": "blocked.txt", "content": "x"})

    assert (tmp_path / "blocked.txt").exists() is False


def test_review_mode_fs_edit_requires_approval_and_does_not_write(tmp_path: Path) -> None:
    target = tmp_path / "blocked.txt"
    target.write_text("alpha\n", encoding="utf-8")
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        surface=NoopSurface(),
        store=_store(tmp_path),
        mode="review",
        yes=False,
    )

    with pytest.raises(AgentRuntimeError, match="User declined: fs_edit"):
        tools["fs_edit"].run(
            {
                "path": "blocked.txt",
                "edits": [{"op": "replace_exact", "target": "alpha", "replacement": "beta"}],
            }
        )

    assert target.read_text(encoding="utf-8") == "alpha\n"


def test_run_turn_stops_without_retry_when_approval_declined(tmp_path: Path) -> None:
    target = tmp_path / "blocked.txt"
    target.write_text("alpha\n", encoding="utf-8")
    sessions_dir = tmp_path / "sessions"

    class DenyingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approvals: list[ApprovalRequest] = []
            self.assistant_done: list[str] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approvals.append(request)
            return ApprovalDecision(allow=False)

        def on_assistant_message_done(self, text: str) -> None:
            self.assistant_done.append(text)

    surface = DenyingSurface()
    cfg = AppConfig(model="test-model", routing_mode="code_only")
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="approval-decline-terminal",
        surface=surface,
    )
    fake_client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc1",
                        name="fs_edit",
                        arguments={
                            "path": "blocked.txt",
                            "edits": [
                                {
                                    "op": "replace_exact",
                                    "target": "alpha",
                                    "replacement": "beta",
                                }
                            ],
                        },
                    )
                ],
                raw={},
            ),
            LLMResponse(content="retrying declined edit", tool_calls=[], raw={}),
        ]
    )
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Change alpha to beta.")
    finally:
        session.close()

    assert exit_code == 1
    assert fake_client.calls == 1
    assert [request.kind for request in surface.approvals] == ["fs_edit"]
    assert target.read_text(encoding="utf-8") == "alpha\n"
    assert surface.assistant_done == [
        "The request to edit file was declined. That action did not run. "
        "I stopped without retrying it."
    ]

    events = list(read_session_events(sessions_dir / "approval-decline-terminal.jsonl"))
    fs_edit_calls = [
        event.get("payload", {})
        for event in events
        if event.get("type") == "tool_call" and event.get("payload", {}).get("name") == "fs_edit"
    ]
    assert len(fs_edit_calls) == 1
    assert fs_edit_calls[0]["tool_call_id"] == "tc1"
    tool_results = [
        event.get("payload", {}).get("result", {})
        for event in events
        if event.get("type") == "tool_result" and event.get("payload", {}).get("name") == "fs_edit"
    ]
    assert tool_results == [
        {
            "error_code": "approval_denied",
            "status": "approval_declined",
            "approval_declined": True,
            "approval_kind": "fs_edit",
            "message": "User declined: fs_edit",
        }
    ]
    assert next(
        event["payload"]["guardrail_denial"]
        for event in events
        if event.get("type") == "tool_result"
    ) == {"error_code": "approval_denied"}
    assert any(
        event.get("type") == "approval_declined"
        and event.get("payload", {}).get("tool_name") == "fs_edit"
        for event in events
    )
    assert any(
        event.get("type") == "final"
        and "stopped without retrying" in str(event.get("payload", {}).get("content") or "")
        for event in events
    )
    assert not any(
        event.get("type") == "warning"
        and event.get("payload", {}).get("warning") == "adaptive_temperature_retry"
        for event in events
    )


def test_an_owl_says_what_it_did_after_a_declined_action_without_running_it_again(
    tmp_path: Path,
) -> None:
    target = tmp_path / "blocked.txt"
    target.write_text("alpha\n", encoding="utf-8")
    later = tmp_path / "later.txt"

    class DenyingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approvals: list[ApprovalRequest] = []
            self.assistant_done: list[str] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approvals.append(request)
            return ApprovalDecision(allow=False)

        def on_assistant_message_done(self, text: str) -> None:
            self.assistant_done.append(text)

    class RecordingClient(_FakeClient):
        def __init__(self, responses: list[LLMResponse]) -> None:
            super().__init__(responses)
            self.requests: list[tuple[list[dict[str, Any]], Any]] = []

        def chat(self, *, messages, tools=None, **_options):  # type: ignore[no-untyped-def,override]
            self.requests.append(([dict(message) for message in messages], tools))
            return super().chat(messages=messages, tools=tools)

    account = "Ο φάκελος διαβάστηκε. Η αλλαγή δεν εγκρίθηκε, οπότε το αρχείο έμεινε ίδιο."
    surface = DenyingSurface()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only").for_owl(),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=True,
        api_key_override="override-key",
        surface=surface,
    )
    session.owl_turn_updates = True
    client = RecordingClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc1",
                        name="fs_edit",
                        arguments={
                            "path": "blocked.txt",
                            "edits": [
                                {"op": "replace_exact", "target": "alpha", "replacement": "beta"}
                            ],
                        },
                    ),
                    ToolCall(
                        id="tc2",
                        name="fs_write",
                        arguments={"path": "later.txt", "content": "must not be written"},
                    ),
                ],
                raw={},
            ),
            LLMResponse(content=account, tool_calls=[], raw={}),
        ]
    )
    session.client = client  # type: ignore[assignment]
    try:
        assert session.run_turn("Άλλαξε το alpha σε beta και γράψε το later.txt.") == 0
    finally:
        session.close()

    assert [request.kind for request in surface.approvals] == ["fs_edit"]
    assert target.read_text(encoding="utf-8") == "alpha\n"
    assert not later.exists()
    assert client.calls == 2
    messages, _tools = client.requests[1]
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    assert {"tc1", "tc2"} <= answered
    assert any(m.get("role") == "system" and OWL_STEP_DECLINED in m["content"] for m in messages)
    assert surface.assistant_done[-1] == account


@pytest.mark.parametrize("status", [None, "denied", "expired"])
@pytest.mark.parametrize("asks_with_the_write", [False, True])
def test_a_declined_outside_file_is_not_written_and_the_model_gets_no_other_try(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str | None, asks_with_the_write: bool
) -> None:
    """Where the sandbox can open a folder (Windows, macOS), the one card comes with the write.
    Elsewhere the question about the file itself comes first."""
    if asks_with_the_write and os.name != "nt":
        monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt" if asks_with_the_write else "host"),
    )
    root = tmp_path / "project"
    root.mkdir()
    target = tmp_path / "report.txt"

    class DenyingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approvals: list[ApprovalRequest] = []
            self.model_calls = 0

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approvals.append(request)
            self.model_calls = client.calls
            return ApprovalDecision(allow=False, status=status)

        def standing_approval(self, request: ApprovalRequest) -> None:
            return None  # A host that has permission rules, none about this.

    surface = DenyingSurface()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=root,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=True,
        api_key_override="override-key",
        surface=surface,
    )
    client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="declare",
                        name="task_artifacts",
                        arguments={
                            "paths": [
                                {
                                    "name": str(target),
                                    "directory": "",
                                    "role": "required_output",
                                    "location": "workspace",
                                }
                            ]
                        },
                    )
                ],
                raw={},
            ),
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="must-not-run",
                        name="fs_write",
                        arguments={"path": str(target), "content": "must not be written"},
                    )
                ],
                raw={},
            ),
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="another-way",
                        name="shell_run",
                        arguments={"cmd": f"echo x > '{target}'"},
                    )
                ],
                raw={},
            ),
        ]
    )
    session.client = client  # type: ignore[assignment]
    try:
        assert session.run_turn(f'Create "{target}".') == 1
        [card] = surface.approvals
        if asks_with_the_write:
            assert card.kind == "sandbox_access" and "Create a new file" in card.reason
            assert surface.model_calls == 2
        else:
            assert card.preview.startswith("Read file metadata only")
            assert surface.model_calls == 1
        # Nothing after the answer: no other way, and no other question.
        assert client.calls == surface.model_calls
        assert not target.exists()
        assert session.last_turn_outcome["reason"] == "approval_declined"
    finally:
        session.close()


def test_review_mode_fs_delete_requires_approval_and_does_not_delete(tmp_path: Path) -> None:
    target = tmp_path / "blocked.txt"
    target.write_text("alpha\n", encoding="utf-8")
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        surface=NoopSurface(),
        store=_store(tmp_path),
        mode="review",
        yes=False,
        non_interactive=False,
    )

    with pytest.raises(AgentRuntimeError, match="User declined: fs_delete"):
        tools["fs_delete"].run({"path": "blocked.txt"})

    assert target.exists() is True
    assert target.read_text(encoding="utf-8") == "alpha\n"


def test_review_mode_shell_run_requires_approval(tmp_path: Path) -> None:
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        surface=NoopSurface(),
        store=_store(tmp_path),
        mode="review",
        yes=False,
    )

    # "echo hi" would run unasked: read-only commands need no approval (read_only_commands).
    with pytest.raises(AgentRuntimeError, match="User declined: shell_run"):
        tools["shell_run"].run({"cmd": "make build"})


def test_review_mode_non_interactive_can_use_host_managed_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise approval routing and the approved write without requiring an OS worker.
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")

    class HostApprovalSurface(NoopSurface):
        host_managed_approvals = True

        def __init__(self) -> None:
            self.requests: list[ApprovalRequest] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.requests.append(request)
            return ApprovalDecision(allow=True)

    surface = HostApprovalSurface()
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=_store(tmp_path),
        mode="review",
        yes=False,
        non_interactive=True,
    )

    tools["fs_write"].run({"path": "allowed.txt", "content": "x"})

    assert (tmp_path / "allowed.txt").read_text(encoding="utf-8") == "x"
    assert len(surface.requests) == 1
    assert surface.requests[0].kind == "fs_write"


def test_run_turn_stops_without_shell_start_or_retry_when_host_fallback_is_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    import alysis_code.sandbox_runner as sandbox_runner_mod

    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "strict")
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_BACKEND", "bwrap")
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_FALLBACK", "ask")
    real_which = shutil.which
    monkeypatch.setattr(
        sandbox_runner_mod.shutil,
        "which",
        lambda name, *args, **kwargs: (
            None if name == "bwrap" else real_which(name, *args, **kwargs)
        ),
    )
    starts: list[str] = []

    class RecordingFallbackRunner:
        requires_command_approval = True

        def run(self, *, cmd: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            starts.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "recorded", "")

    class DenyingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approvals: list[ApprovalRequest] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approvals.append(request)
            return ApprovalDecision(allow=False)

    runner = RecordingFallbackRunner()
    monkeypatch.setattr(agent_loop_mod, "build_shell_runner", lambda **_kwargs: runner)
    surface = DenyingSurface()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="host-fallback-decline-terminal",
        surface=surface,
    )
    fake_client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="tc1", name="shell_run", arguments={"cmd": "pwd"})],
                raw={},
            ),
            LLMResponse(content="retrying declined command", tool_calls=[], raw={}),
        ]
    )
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Inspect the current directory.")
    finally:
        session.close()

    assert exit_code == 1
    assert starts == []
    assert fake_client.calls == 1
    assert [(r.kind, r.command) for r in surface.approvals] == [("shell_run", "pwd")]
    assert "No sandbox is available" in surface.approvals[0].reason
    events = list(
        read_session_events(tmp_path / "sessions" / "host-fallback-decline-terminal.jsonl")
    )
    tool_calls = [event["payload"] for event in events if event.get("type") == "tool_call"]
    assert [(call["name"], call["tool_call_id"]) for call in tool_calls] == [("shell_run", "tc1")]
    tool_results = [event["payload"] for event in events if event.get("type") == "tool_result"]
    assert len(tool_results) == 1
    assert tool_results[0]["result"]["approval_declined"] is True
    assert tool_results[0]["result"]["approval_kind"] == "shell_run"


@pytest.mark.parametrize("scoped", [False, True])
def test_review_mode_fs_write_escape_path_rejected_before_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scoped: bool
) -> None:
    from alysis_code.agent import scoped_access

    access_type = scoped_access.ScopedAccess
    monkeypatch.setattr(
        scoped_access,
        "ScopedAccess",
        lambda **kwargs: access_type(**{**kwargs, "enabled": scoped}),
    )
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "private-config"))
    root = tmp_path / "workspace"
    root.mkdir()

    class RecordingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approval_calls = 0
            self.patch_events = 0

        def request_approval(self, request):  # type: ignore[no-untyped-def]
            self.approval_calls += 1
            return super().request_approval(request)

        def on_patch_generated(self, event):  # type: ignore[no-untyped-def]
            self.patch_events += 1
            super().on_patch_generated(event)

    surface = RecordingSurface()
    tools = build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=_store(root),
        mode="review",
        yes=False,
    )

    if scoped:
        # Policy refusal precedes native sandbox launch on every host.
        monkeypatch.setattr(
            "alysis_code.sandbox_runner.select_shell_sandbox_backend",
            lambda _: SimpleNamespace(backend="seatbelt"),
        )
    message = (
        r"Blocked (?:write to protected|read of private) host" if scoped else "Path escapes root"
    )
    with pytest.raises(AgentRuntimeError, match=message) as refused:
        path = str(tmp_path / "evil.txt") if scoped else "../evil.txt"
        tools["fs_write"].run({"path": path, "content": "x"})

    if scoped:
        assert refused.value.result_payload["error_code"] == "scoped_file_access_refused"
        assert refused.value.result_payload["dispatch_state"] == "not_dispatched"
        assert refused.value.result_payload["retryable"] is False
    assert not (tmp_path / "evil.txt").exists()
    assert surface.approval_calls == 0
    assert surface.patch_events == 0


def test_hidden_approval_surface_forwards_only_approval_requests() -> None:
    class RecordingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approval_calls = 0
            self.progress_updates = 0
            self.errors = 0

        def on_progress_update(self, message: str) -> None:
            _ = message
            self.progress_updates += 1

        def on_error(self, err: str) -> None:
            _ = err
            self.errors += 1

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approval_calls += 1
            assert request.kind == "fs_write"
            return ApprovalDecision(allow=True)

    parent_surface = RecordingSurface()
    hidden_surface = HiddenApprovalSurface(parent_surface)

    decision = hidden_surface.request_approval(
        ApprovalRequest(
            kind="fs_write",
            reason="nested review write",
            preview="write file",
            files=["demo.txt"],
        )
    )
    hidden_surface.on_progress_update("nested progress")
    hidden_surface.on_error("nested error")

    assert decision.allow is True
    assert parent_surface.approval_calls == 1
    assert parent_surface.progress_updates == 0
    assert parent_surface.errors == 0


@pytest.mark.parametrize("status", ["denied", "expired"])
def test_an_owl_leaves_a_step_nobody_answered_ready_for_when_the_person_is_back(
    tmp_path: Path, status: str
) -> None:
    """An owl woken by a mail wrote an answer, and its card waited while the person was away. Its
    report said only that the mail wasn't sent, so their "send it" the next morning came with
    nothing to send. It is told to leave all of it in its reply; a no is still a no."""
    seen = []

    class Surface(NoopSurface):
        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            return ApprovalDecision(allow=False, status=status)

    class Client(_FakeClient):
        def chat(self, *, messages, tools=None, **_options):  # type: ignore[no-untyped-def,override]
            seen.append(([dict(message) for message in messages], tools))
            return super().chat(messages=messages, tools=tools)

    report = "Έγραψα στον Κώστα: «Ναι, την Πέμπτη στις 10.» Να το στείλω;"
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only").for_owl(),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=True,
        api_key_override="override-key",
        surface=Surface(),
    )
    session.owl_turn_updates = True
    write = ToolCall(id="tc1", name="fs_write", arguments={"path": "a.txt", "content": "Ναι"})
    session.client = Client(  # type: ignore[assignment]
        [
            LLMResponse(content="", tool_calls=[write], raw={}),
            LLMResponse(content=report, tool_calls=[], raw={}),
        ]
    )
    try:
        assert session.run_turn("Απάντησε στο νέο email.") == (1 if status == "expired" else 0)
    finally:
        session.close()
    messages, tools = seen[1]
    assert status == "denied" or tools is None
    told = str(messages)
    assert ("nobody answered the request to" in told) is (status == "expired")
    assert (OWL_STEP_DECLINED in told) is (status == "denied")
    assert (UNANSWERED_STEP in told) is (status == "expired")


@pytest.mark.parametrize("code", ["approval_denied", "approval_expired"])
def test_a_mail_card_nobody_answered_is_not_told_to_the_owl_as_a_no(
    tmp_path: Path, code: str
) -> None:
    """The card of a mail ends with a result, not with a declined approval. Its result said that
    nobody had answered, and the last word before the owl's report said "not approved"."""
    seen = []

    class Client(_FakeClient):
        def chat(self, *, messages, tools=None, **_options):  # type: ignore[no-untyped-def,override]
            seen.append(([dict(message) for message in messages], tools))
            return super().chat(messages=messages, tools=tools)

    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only").for_owl(),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=True,
        api_key_override="override-key",
        surface=NoopSurface(),
    )
    session.owl_turn_updates = True

    def send(_args: dict[str, Any]) -> dict[str, Any]:
        raise AgentRuntimeError(
            "The message wasn't sent.",
            result_payload={"error_code": code, "dispatch_state": "not_dispatched"},
        )

    session.tools["send_mail"] = ToolDef("send_mail", "Send a mail.", {"type": "object"}, send, {})
    session.client = Client(  # type: ignore[assignment]
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id="tc1", name="send_mail", arguments={})], raw={}
            ),
            LLMResponse(content="Να το στείλω;", tool_calls=[], raw={}),
        ]
    )
    try:
        exit_code = session.run_turn("Απάντησε στο νέο email.")
        assert exit_code == (1 if code == "approval_expired" else 0)
    finally:
        session.close()
    messages, tools = seen[1]
    assert code == "approval_denied" or tools is None
    told = str(messages)
    assert ("nobody answered the request to" in told) is (code == "approval_expired")
    assert (OWL_STEP_DECLINED in told) is (code == "approval_denied")


def test_run_turn_stops_when_nobody_answers_the_approval(tmp_path: Path) -> None:
    """QA-005: an approval nobody answered stops the turn. The model is not asked again, so it
    cannot look for another route to the same action or ask again through a helper."""
    target = tmp_path / "blocked.txt"
    target.write_text("alpha\n", encoding="utf-8")
    sessions_dir = tmp_path / "sessions"

    class UnansweredSurface(NoopSurface):
        def __init__(self) -> None:
            self.approvals: list[ApprovalRequest] = []
            self.assistant_done: list[str] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approvals.append(request)
            return ApprovalDecision(allow=False, status="expired")

        def on_assistant_message_done(self, text: str) -> None:
            self.assistant_done.append(text)

    surface = UnansweredSurface()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override="approval-expiry-terminal",
        surface=surface,
    )
    edit = {"op": "replace_exact", "target": "alpha", "replacement": "beta"}
    fake_client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="tc1",
                        name="fs_edit",
                        arguments={"path": "blocked.txt", "edits": [edit]},
                    )
                ],
                raw={},
            ),
            LLMResponse(content="trying another way", tool_calls=[], raw={}),
        ]
    )
    session.client = fake_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Change alpha to beta.")
        helper_stop = _child_approval_stop(session)
    finally:
        session.close()

    assert exit_code == 1
    assert fake_client.calls == 1
    assert [request.kind for request in surface.approvals] == ["fs_edit"]
    assert target.read_text(encoding="utf-8") == "alpha\n"
    assert surface.assistant_done == [
        "Nobody answered the request to edit file in time. That action did not run, and I "
        "stopped without trying another way. Send a message when you want me to continue."
    ]
    events = list(read_session_events(sessions_dir / "approval-expiry-terminal.jsonl"))
    stops = [event["payload"] for event in events if event.get("type") == "approval_declined"]
    assert [(stop["tool_name"], stop["approval_status"]) for stop in stops] == [
        ("fs_edit", "expired")
    ]
    # Run as a helper, this is what its parent reads to stop as well.
    assert helper_stop == {"approval_kind": "fs_edit", "status": "expired"}


@pytest.mark.parametrize("status", ["denied", "expired"])
def test_a_turn_that_ends_at_an_approval_says_what_it_already_changed(
    tmp_path: Path, status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model has no say after the answer, so the reply itself names this turn's changes."""
    # The edits have to land. What the reply says doesn't depend on the sandbox, and not
    # every test machine can run one (on GitHub's Windows runners these edits fail).
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    for name in ("πριν.txt", "σημείωση.txt", "blocked.txt"):
        (tmp_path / name).write_text("alpha\n", encoding="utf-8")

    class Surface(NoopSurface):
        def __init__(self) -> None:
            self.replies: list[str] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            if "blocked.txt" in " ".join(map(str, request.files)):
                return ApprovalDecision(allow=False, status=status)
            return ApprovalDecision(allow=True)

        def on_assistant_message_done(self, text: str) -> None:
            self.replies.append(text)

    def edit(name: str) -> LLMResponse:
        change = {"op": "replace_exact", "target": "alpha", "replacement": "beta"}
        call = ToolCall(id=name, name="fs_edit", arguments={"path": name, "edits": [change]})
        return LLMResponse(content="", tool_calls=[call], raw={})

    surface = Surface()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=tmp_path / "sessions",
        session_id_override="changed-before-approval",
        surface=surface,
    )
    session.client = _FakeClient(  # type: ignore[assignment]
        [
            edit("πριν.txt"),
            LLMResponse(content="Έγινε.", tool_calls=[], raw={}),
            edit("σημείωση.txt"),
            edit("blocked.txt"),
        ]
    )
    try:
        session.run_turn("Change alpha to beta in πριν.txt.")
        session.run_turn("Now change σημείωση.txt and blocked.txt.")
    finally:
        session.close()

    assert (tmp_path / "blocked.txt").read_text(encoding="utf-8") == "alpha\n"
    assert "What I had already changed before that stays: `σημείωση.txt`." in surface.replies[-1]
    assert "πριν.txt" not in surface.replies[-1]
    events = read_session_events(tmp_path / "sessions" / "changed-before-approval.jsonl")
    stop = next(event["payload"] for event in events if event.get("type") == "approval_declined")
    assert (stop["changed_files"], stop["changed_files_total"]) == (["σημείωση.txt"], 1)


@pytest.mark.parametrize(
    ("changed", "declined", "full"),
    [
        # Another file of that name: outside, in another folder, or in a command.
        ("σημείωση.txt", {"path": "/home/maria/Έγγραφα/σημείωση.txt"}, True),
        ("note.txt", {"path": "C:\\Users\\Maria\\Documents\\Note.txt"}, True),
        ("a/Größe.txt", {"paths": ["b/Größe.txt", "x.txt"]}, True),
        ("note.txt", {"cmd": "Remove-Item 'C:\\Alte Briefe\\note.txt'"}, True),
        # The same file, or none of that name.
        ("note.txt", {"path": "note.txt"}, False),
        ("a/Größe.txt", {"path": "a\\Größe.txt"}, False),
        ("note.txt", {"path": "{root}/note.txt"}, False),
        ("note.txt", {"path": "/home/maria/old-note.txt"}, False),
        ("note.txt", {"path": "/home/maria/note.txt.bak"}, False),
        ("note.txt", {"cmd": "del *.txt"}, False),
    ],
)
def test_a_changed_file_is_told_from_the_declined_one_of_the_same_name(
    tmp_path: Path, changed: str, declined: dict[str, object], full: bool
) -> None:
    asked = {
        key: value.replace("{root}", str(tmp_path)) if isinstance(value, str) else value
        for key, value in declined.items()
    }
    shown = _kept_file_names([changed, "/elsewhere/z.txt"], root=tmp_path, declined=asked)
    assert shown[0] == (str(tmp_path / changed) if full else changed)
    assert Path(shown[1]) == Path("/elsewhere/z.txt")


def test_a_long_document_that_names_a_changed_file_often_is_no_wait(tmp_path: Path) -> None:
    import time

    declined = {"path": "άλλο.md", "content": "Δες σημείωση.txt και b/σημείωση.txt εδώ\n" * 20_000}
    started = time.monotonic()
    shown = _kept_file_names(["σημείωση.txt", "b/σημείωση.txt"], root=tmp_path, declined=declined)
    # Looking through the whole document at each mention took minutes.
    assert time.monotonic() - started < 10
    assert shown == [str(tmp_path / "σημείωση.txt"), str(tmp_path / "b/σημείωση.txt")]


def test_a_long_list_of_changed_files_is_cut_and_counted() -> None:
    text = _approval_declined_final_text(
        tool_name="fs_edit",
        approval_kind="fs_edit",
        changed_files=[f"αρχείο {number}.txt" for number in range(13)],
    )
    assert "`αρχείο 9.txt` and 3 more." in text and "αρχείο 10.txt" not in text


@pytest.mark.parametrize("status", ["declined", "expired"])
def test_a_helper_that_stopped_on_an_approval_stops_its_parent(status: str) -> None:
    result = {
        "error": "Subagent 'worker' failed.",
        "stopped_on_approval": {"approval_kind": "shell_run", "status": status},
    }
    with pytest.raises(ApprovalDeclinedError) as caught:
        _raise_if_helper_stopped_on_approval(result)
    assert (caught.value.approval_kind, caught.value.status) == ("shell_run", status)
    # An approval nobody answered is not a person's no, and the helper's result goes with it.
    assert str(caught.value) == (
        "Nobody answered the shell_run approval in time"
        if status == "expired"
        else "User declined: shell_run"
    )
    assert result.items() <= (caught.value.result_payload or {}).items()
    _raise_if_helper_stopped_on_approval({"error": "Subagent 'worker' failed."})
    _raise_if_helper_stopped_on_approval("not a result")


def test_a_helpers_stop_is_named_by_what_it_asked_for() -> None:
    assert _approval_declined_final_text(
        tool_name="subagent_run", approval_kind="shell_run", status="expired"
    ).startswith("Nobody answered the request to run command in time.")
    assert _approval_declined_final_text(
        tool_name="subagent_run", approval_kind="shell_run"
    ).startswith("The request to run command was declined.")


@pytest.mark.parametrize("status", ["denied", "expired"])
def test_parent_turn_stops_when_its_helpers_approval_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """QA-005: a helper whose approval was declined or went unanswered stops its parent too,
    so neither the parent nor another helper asks the same person again."""
    from alysis_code.subagents import SubagentDefinition

    target = tmp_path / "blocked.txt"
    target.write_text("alpha\n", encoding="utf-8")
    sessions_dir = tmp_path / "sessions"

    class EndingSurface(NoopSurface):
        def __init__(self) -> None:
            self.approvals: list[str] = []
            self.assistant_done: list[str] = []

        def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            self.approvals.append(request.kind)
            return ApprovalDecision(allow=False, status=status)

        def on_assistant_message_done(self, text: str) -> None:
            self.assistant_done.append(text)

    edit = {"op": "replace_exact", "target": "alpha", "replacement": "beta"}
    child_client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="child-edit",
                        name="fs_edit",
                        arguments={"path": "blocked.txt", "edits": [edit]},
                    )
                ],
                raw={},
            ),
            LLMResponse(content="trying another way", tool_calls=[], raw={}),
        ]
    )
    real_create_session = agent_loop_mod.create_session

    def create_with_child_client(**kwargs: Any) -> Any:
        session = real_create_session(**kwargs)
        if session.subagent_depth > 0:
            session.client = child_client  # type: ignore[assignment]
        return session

    monkeypatch.setattr(agent_loop_mod, "create_session", create_with_child_client)
    surface = EndingSurface()
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only"),
        root=tmp_path,
        mode="review",
        yes=False,
        max_steps=5,
        no_log=False,
        api_key_override="override-key",
        session_log_dir_override=sessions_dir,
        session_id_override=f"helper-approval-{status}",
        surface=surface,
        subagents_enabled=True,
        subagent_registry={
            "editor": SubagentDefinition(
                name="editor",
                description="Edit the requested file.",
                system_prompt="Edit the requested file.",
                mode="review",
            )
        },
    )
    parent_client = _FakeClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(
                        id="delegate",
                        name="subagent_run",
                        arguments={"name": "editor", "task": "Change alpha to beta."},
                    )
                ],
                raw={},
            ),
            LLMResponse(content="asking another helper", tool_calls=[], raw={}),
        ]
    )
    session.client = parent_client  # type: ignore[assignment]

    try:
        exit_code = session.run_turn("Change alpha to beta in blocked.txt.")
    finally:
        session.close()

    assert exit_code == 1
    assert (parent_client.calls, child_client.calls) == (1, 1)
    assert surface.approvals == ["fs_edit"]
    assert target.read_text(encoding="utf-8") == "alpha\n"
    expected_start = (
        "Nobody answered the request to edit file in time."
        if status == "expired"
        else "The request to edit file was declined."
    )
    assert surface.assistant_done[-1].startswith(expected_start)
    events = list(read_session_events(sessions_dir / f"helper-approval-{status}.jsonl"))
    stops = [event["payload"] for event in events if event.get("type") == "approval_declined"]
    assert [(stop["tool_name"], stop["approval_status"]) for stop in stops] == [
        ("subagent_run", "expired" if status == "expired" else "declined")
    ]
    # What the parent records for the helper call: who stopped and why, plus the helper's own
    # result, so a later turn does not read an unanswered approval as a person's no.
    [delegate] = [
        event["payload"]["result"]
        for event in events
        if event.get("type") == "tool_result" and event["payload"].get("tool_call_id") == "delegate"
    ]
    assert delegate["status"] == "approval_declined"
    assert delegate["error_code"] == (
        "approval_expired" if status == "expired" else "approval_denied"
    )
    assert delegate["message"] == (
        "Nobody answered the fs_edit approval in time"
        if status == "expired"
        else "User declined: fs_edit"
    )
    assert delegate["subagent"] == "editor"
    assert delegate["subagent_session_id"]
    assert delegate["final_text"].startswith(expected_start)
