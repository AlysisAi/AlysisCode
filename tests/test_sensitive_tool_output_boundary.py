from __future__ import annotations

import copy
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from alysis_code.agent.sensitive_output import (
    canonicalize_ephemeral_response_for_dispatch,
    collect_sensitive_response_taints,
    redact_sensitive_response_for_persistence,
    redact_sensitive_response_taints,
    redact_sensitive_tool_arguments,
    redact_sensitive_tool_result,
    sensitive_tool_boundary,
    strip_ephemeral_provider_state_for_persistence,
)
from alysis_code.agent_loop import AgentSession, ToolDef
from alysis_code.compaction.tool_output_offload import ToolOutputOffloader
from alysis_code.config import AppConfig
from alysis_code.hooks.models import HookDispatchResult
from alysis_code.llm.metadata import (
    ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY,
    GEMINI_GENERATE_CONTENT_PROVIDER_METADATA_KEY,
    OPENAI_RESPONSES_PROVIDER_METADATA_KEY,
    ROUTE_IDENTITY_PROVIDER_METADATA_KEY,
)
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.model_registry import ModelMeta
from alysis_code.session_artifacts import SessionArtifactLayout
from alysis_code.session_store import SessionStore
from alysis_code.surface.events import (
    Event,
    ToolCallCompleted,
    ToolCallProgress,
    ToolCallStarted,
)
from alysis_code.surface.noop_surface import NoopSurface
from alysis_code.usage_tracker import UsageSummary

_CANARY = "ALYSIS_SECRET_CANARY_7dc6f758"
_ERROR_CANARY = "ALYSIS_EXCEPTION_CANARY_c18afe42"


class _FakeRegistry:
    def get(self, model_name: str) -> ModelMeta:
        return ModelMeta(
            model_name=model_name,
            context_window_tokens=8192,
            max_output_tokens=2048,
            input_cost_per_token=None,
            output_cost_per_token=None,
            raw_metadata={},
            source="fallback",
        )


class _ScriptedClient:
    model = "test-model"
    temperature = 0.2

    def __init__(
        self,
        responses: list[LLMResponse | BaseException],
        *,
        reasoning_delta: str | None = None,
    ) -> None:
        self.responses = list(responses)
        self.calls = 0
        # Keep the host's request objects by reference. The runtime must scrub
        # the one-call-only sensitive material after the provider consumes it.
        self.request_references: list[list[dict[str, Any]]] = []
        self.saw_canary_during_call: list[bool] = []
        self.request_snapshots: list[str] = []
        self.stream_flags: list[bool] = []
        self.reasoning_callback_flags: list[bool] = []
        self.reasoning_delta = reasoning_delta
        if reasoning_delta is not None:
            self.reasoning_trace_capability = SimpleNamespace(
                has_safe_summary=True,
                supports_buffered=True,
                supports_streaming=True,
            )

    def chat(self, *, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        self.request_references.append(messages)
        request_snapshot = _serialized(messages)
        self.request_snapshots.append(request_snapshot)
        self.saw_canary_during_call.append(_CANARY in request_snapshot)
        response = self.responses[min(self.calls, len(self.responses) - 1)]
        self.calls += 1
        stream = bool(kwargs.get("stream"))
        self.stream_flags.append(stream)
        on_reasoning_delta = kwargs.get("on_reasoning_delta")
        self.reasoning_callback_flags.append(callable(on_reasoning_delta))
        if callable(on_reasoning_delta) and self.reasoning_delta:
            on_reasoning_delta(self.reasoning_delta)
        if isinstance(response, BaseException):
            raise response
        on_text_delta = kwargs.get("on_text_delta")
        if stream and callable(on_text_delta) and response.content:
            on_text_delta(response.content)
        return response


class _RecordingSurface(NoopSurface):
    def __init__(self) -> None:
        self.events: list[Event] = []
        self.legacy_events: list[Any] = []
        self.message_events: list[dict[str, Any]] = []
        self.assistant_messages: list[str] = []
        self.reasoning_events: list[dict[str, str]] = []

    def on_reasoning_start(self, block_id: str) -> None:
        self.reasoning_events.append({"event": "start", "value": block_id})

    def on_reasoning_token(self, delta: str) -> None:
        self.reasoning_events.append({"event": "token", "value": delta})

    def on_reasoning_end(self, block_id: str) -> None:
        self.reasoning_events.append({"event": "end", "value": block_id})

    def emit_message_delta(
        self,
        text: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self.message_events.append(
            {"event": "delta", "text": text, "worker_id": worker_id, "role": role}
        )

    def emit_message_end(
        self,
        text: str = "",
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self.message_events.append(
            {"event": "end", "text": text, "worker_id": worker_id, "role": role}
        )

    def on_assistant_message_done(self, text: str) -> None:
        self.assistant_messages.append(text)

    def emit_tool_call_started(
        self,
        call_id: str,
        name: str,
        arguments_preview: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self.events.append(ToolCallStarted(call_id, name, arguments_preview, worker_id, role))

    def emit_tool_call_progress(
        self,
        call_id: str,
        text: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self.events.append(ToolCallProgress(call_id, text, worker_id, role))

    def emit_tool_call_completed(
        self,
        call_id: str,
        success: bool,
        result_preview: str,
        *,
        worker_id: str | None = None,
        role: str | None = None,
    ) -> None:
        self.events.append(ToolCallCompleted(call_id, success, result_preview, worker_id, role))

    def on_tool_start(self, event: Any) -> None:
        self.legacy_events.append(event)

    def on_tool_output(self, event: Any) -> None:
        self.legacy_events.append(event)

    def on_tool_end(self, event: Any) -> None:
        self.legacy_events.append(event)


class _RecordingHooks:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    def fire_user_prompt_submit(self, **payload: Any) -> HookDispatchResult:
        self.payloads.append(copy.deepcopy(payload))
        return HookDispatchResult()

    def fire_pre_tool_use(self, **payload: Any) -> HookDispatchResult:
        self.payloads.append(copy.deepcopy(payload))
        return HookDispatchResult()

    def fire_post_tool_use(self, **payload: Any) -> HookDispatchResult:
        self.payloads.append(copy.deepcopy(payload))
        return HookDispatchResult()

    def fire_turn_complete(self, **payload: Any) -> HookDispatchResult:
        self.payloads.append(copy.deepcopy(payload))
        return HookDispatchResult()

    def fire_session_end(self, **payload: Any) -> HookDispatchResult:
        self.payloads.append(copy.deepcopy(payload))
        return HookDispatchResult()


class _RecordingDiagnostics:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def event(self, event_type: str, payload: dict[str, Any], *, durable: bool = False) -> None:
        self.events.append(
            {"event_type": event_type, "payload": copy.deepcopy(payload), "durable": durable}
        )


def _serialized(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _make_tool_session(
    tmp_path: Path,
    *,
    tools: dict[str, ToolDef],
    responses: list[LLMResponse | BaseException] | None = None,
    reasoning_delta: str | None = None,
    client: Any = None,
    max_steps: int = 5,
    mode: str = "review",
) -> tuple[AgentSession, Any]:
    if client is None:
        client = _ScriptedClient(responses or [], reasoning_delta=reasoning_delta)
    surface = _RecordingSurface()
    hooks = _RecordingHooks()
    diagnostics = _RecordingDiagnostics()
    store = SessionStore(
        enabled=True,
        sessions_dir=tmp_path / "sessions",
        session_id="ephemeral-tool-contract",
        cwd=str(tmp_path),
        repo_root=str(tmp_path),
    )
    session = AgentSession(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=True),
        root=tmp_path,
        mode=mode,
        yes=False,
        stream=True,
        routing_mode="code_only",
        max_steps=max_steps,
        console=Console(file=io.StringIO(), force_terminal=False),
        surface=surface,
        store=store,
        client=client,  # type: ignore[arg-type]
        model_registry=_FakeRegistry(),  # type: ignore[arg-type]
        usage_summary=UsageSummary(),
        usage_role="main",
        tool_output_offloader=None,
        conversation_compactor=None,
        tool_output_offload_enabled=False,
        conversation_summarization_enabled=False,
        compaction_profile="chat",
        tools=tools,
        tool_list=[tool.as_openai_tool() for tool in tools.values()],
        messages=[{"role": "system", "content": "Ephemeral tool test system prompt."}],
        hook_dispatcher=hooks,  # type: ignore[arg-type]
        crash_diagnostics=diagnostics,  # type: ignore[arg-type]
        verification_enabled=False,
        skills_enabled=False,
    )
    return session, (client, surface, hooks, diagnostics, store)


def _durable_boundary_bundle(
    *,
    client: _ScriptedClient,
    surface: _RecordingSurface,
    hooks: _RecordingHooks,
    diagnostics: _RecordingDiagnostics,
    messages: list[dict[str, Any]],
    log_path: Path,
) -> str:
    return _serialized(
        {
            "store": log_path.read_text(encoding="utf-8"),
            "messages": messages,
            "provider_replay": client.request_references,
            "surface": {
                "tool_events": surface.events,
                "legacy_tool_events": surface.legacy_events,
                "message_events": surface.message_events,
                "assistant_messages": surface.assistant_messages,
                "reasoning_events": surface.reasoning_events,
            },
            "hooks": hooks.payloads,
            "diagnostics": diagnostics.events,
        }
    )


def _make_session(
    tmp_path: Path,
    *,
    tool_result: dict[str, Any] | None = None,
    tool_error: Exception | None = None,
    final_response: str = "Done.",
    final_raw: dict[str, Any] | None = None,
    initial_response: str = f"Preparing {_CANARY}",
    stream: bool = False,
) -> tuple[AgentSession, Any]:
    def run_tool(_args: dict[str, Any]) -> dict[str, Any]:
        if tool_error is not None:
            raise tool_error
        return copy.deepcopy(tool_result or {})

    tool = ToolDef(
        name="fs_read",
        description="test sensitive read",
        parameters={"type": "object", "properties": {}, "required": []},
        run=run_tool,
    )
    client = _ScriptedClient(
        [
            LLMResponse(
                content=initial_response,
                tool_calls=[
                    ToolCall(
                        id="call-sensitive",
                        name="fs_read",
                        arguments={"path": ".env", "content": _CANARY},
                    )
                ],
                raw={"tool_call": {"arguments": _CANARY}},
            ),
            LLMResponse(content=final_response, tool_calls=[], raw=final_raw or {}),
        ]
    )
    surface = _RecordingSurface()
    hooks = _RecordingHooks()
    diagnostics = _RecordingDiagnostics()
    store = SessionStore(
        enabled=True,
        sessions_dir=tmp_path / "sessions",
        session_id="sensitive-boundary",
        cwd=str(tmp_path),
        repo_root=str(tmp_path),
    )
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(tmp_path / "session-artifacts"),
        workspace_root=tmp_path,
        threshold_chars=1,
        preview_chars=1,
    )
    session = AgentSession(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=stream),
        root=tmp_path,
        mode="auto",
        yes=True,
        stream=stream,
        routing_mode="code_only",
        max_steps=4,
        console=Console(file=io.StringIO(), force_terminal=False),
        surface=surface,
        store=store,
        client=client,  # type: ignore[arg-type]
        model_registry=_FakeRegistry(),  # type: ignore[arg-type]
        usage_summary=UsageSummary(),
        usage_role="main",
        tool_output_offloader=offloader,
        conversation_compactor=None,
        tool_output_offload_enabled=True,
        conversation_summarization_enabled=False,
        compaction_profile="chat",
        tools={tool.name: tool},
        tool_list=[tool.as_openai_tool()],
        messages=[{"role": "system", "content": "system prompt"}],
        hook_dispatcher=hooks,  # type: ignore[arg-type]
        crash_diagnostics=diagnostics,  # type: ignore[arg-type]
        verification_enabled=False,
        skills_enabled=False,
    )
    return session, (client, surface, hooks, diagnostics, store)


@pytest.mark.parametrize("host_memory_metadata", [False, True])
def test_sensitive_policy_redacts_every_durable_and_display_boundary(
    tmp_path: Path, host_memory_metadata: bool
) -> None:
    result = {
        "path": ".env",
        "content": _CANARY,
        "_alysis_output_policy": {
            "sensitive": True,
            "persist": "redact",
            "display": "redact",
            "categories": ["environment_file"],
        },
    }
    session, captures = _make_session(tmp_path, tool_result=result)
    if host_memory_metadata:
        session.messages[0]["_memory_turn_id"] = "host-only-turn"
    client, surface, hooks, diagnostics, store = captures
    log_path = store.path
    try:
        assert session.run_turn("Read the approved environment file.") == 0
        in_memory_messages = copy.deepcopy(session.messages)
    finally:
        session.close()

    assert log_path is not None
    persisted = log_path.read_text(encoding="utf-8")
    displayed = _serialized([*surface.events, *surface.legacy_events])
    hook_payloads = _serialized(hooks.payloads)
    diagnostic_payloads = _serialized(diagnostics.events)
    replay_messages = _serialized(in_memory_messages)
    consumed_provider_requests = _serialized(client.request_references)
    artifacts = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in tmp_path.rglob("*")
        if path.is_file() and path != log_path
    )

    for boundary_copy in (
        persisted,
        displayed,
        hook_payloads,
        diagnostic_payloads,
        replay_messages,
        consumed_provider_requests,
        artifacts,
    ):
        assert _CANARY not in boundary_copy

    combined = "\n".join(
        (persisted, displayed, hook_payloads, replay_messages, consumed_provider_requests)
    )
    assert "Sensitive tool output redacted." in combined
    assert "environment_file" in combined
    assert ".env" in combined
    assert client.saw_canary_during_call == [False, True]
    if host_memory_metadata:
        assert "host-only-turn" not in _serialized(client.request_references)
        assert session.messages[0]["_memory_turn_id"] == "host-only-turn"


def test_provider_echo_of_approved_secret_is_taint_redacted_before_every_boundary(
    tmp_path: Path,
) -> None:
    similar_non_secret = "ALYSIS_SECRET_CANARY_7dc6f759"
    echoed_reply = f"Approved value: {_CANARY}. Similar value: {similar_non_secret}."
    result = {
        "path": ".env",
        "content": _CANARY,
        "_alysis_output_policy": {
            "sensitive": True,
            "persist": "redact",
            "display": "redact",
            "categories": ["environment_file"],
        },
    }
    session, captures = _make_session(
        tmp_path,
        tool_result=result,
        final_response=echoed_reply,
        final_raw={"provider_echo": echoed_reply},
        initial_response="Working safely.",
        stream=True,
    )
    client, surface, hooks, diagnostics, store = captures
    log_path = store.path
    try:
        assert session.run_turn("Read the approved environment file.") == 0
        in_memory_messages = copy.deepcopy(session.messages)
    finally:
        session.close()

    assert log_path is not None
    every_boundary = _serialized(
        {
            "session": log_path.read_text(encoding="utf-8"),
            "surface": [*surface.events, *surface.legacy_events],
            "hooks": hooks.payloads,
            "diagnostics": diagnostics.events,
            "messages": in_memory_messages,
            "provider_requests": client.request_references,
        }
    )
    assert _CANARY not in every_boundary
    assert "[redacted: approved sensitive content]" in every_boundary
    assert similar_non_secret in every_boundary
    assert client.stream_flags == [True, False]


def test_exact_taint_redaction_leaves_similar_and_non_sensitive_values_unchanged() -> None:
    arguments = {"path": ".env"}
    result = {
        "path": ".env",
        "content": _CANARY,
        "_alysis_output_policy": {
            "sensitive": True,
            "persist": "redact",
            "display": "redact",
            "categories": ["environment_file"],
        },
    }
    taints = collect_sensitive_response_taints("fs_read", arguments, result)
    similar = "ALYSIS_SECRET_CANARY_7dc6f759"
    response = LLMResponse(
        content=f"secret={_CANARY}; similar={similar}",
        tool_calls=[],
        raw={"secret": _CANARY, "similar": similar},
    )

    safe = redact_sensitive_response_taints(response, taints)
    ordinary = LLMResponse(content="ordinary", tool_calls=[], raw={"value": "ordinary"})

    assert _CANARY not in _serialized(safe)
    assert similar in safe.content
    assert safe.raw["similar"] == similar
    assert redact_sensitive_response_taints(ordinary, taints) is ordinary


def test_short_taint_preserves_provider_linkage_and_opaque_replay_state() -> None:
    call_id = "call_protocol_0"
    response = LLMResponse(
        content="Visible value 0",
        tool_calls=[
            ToolCall(
                id=call_id,
                name="record_update",
                arguments={"action": "set_value", "text": "0"},
                provider_metadata={
                    GEMINI_GENERATE_CONTENT_PROVIDER_METADATA_KEY: {
                        "content": {
                            "role": "malformed_role_0",
                            "parts": [
                                {
                                    "thoughtSignature": "0",
                                    "functionResponse": {"id": "0", "name": "0"},
                                }
                            ],
                        }
                    }
                },
            )
        ],
        raw={"provider_echo": "Visible value 0", "call_id": call_id},
        response_model="model-0",
        provider_metadata={
            ROUTE_IDENTITY_PROVIDER_METADATA_KEY: {
                "version": 1,
                "fingerprint": "route_fingerprint_0",
            },
            OPENAI_RESPONSES_PROVIDER_METADATA_KEY: {
                "response_id": "response_0",
                "request_plan": {
                    "request_message_count": 2,
                    "request_messages_signature": "signature_0",
                },
                "output_items": [
                    {
                        "type": "function_call",
                        "id": "function_item_0",
                        "call_id": call_id,
                        "name": "record_update",
                        "status": "completed",
                        "arguments": '{"action":"set_value","text":"0"}',
                        "encrypted_content": "0",
                        "role": "0",
                    },
                    {
                        "type": "reasoning",
                        "id": "reasoning_item_0",
                        "encrypted_content": "opaque_reasoning_0",
                        "call_id": "0",
                        "name": "0",
                        "role": "0",
                        "summary": [{"type": "summary_text", "text": "Saw 0"}],
                    },
                    {
                        "type": "message",
                        "id": "message_item_0",
                        "role": "assistant",
                        "status": "completed",
                        "name": "0",
                        "call_id": "0",
                        "encrypted_content": "0",
                        "content": [{"type": "output_text", "text": "Saw 0"}],
                    },
                    {
                        "type": "malformed_0",
                        "id": "untrusted_0",
                        "status": "untrusted_0",
                    },
                ],
            },
            ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY: {
                "message_id": "message_0",
                "request_plan": {"request_messages_signature": "anthropic_signature_0"},
                "content_blocks": [
                    {
                        "type": "thinking",
                        "thinking": "Saw 0",
                        "signature": "opaque_thinking_0",
                    },
                    {
                        "type": "tool_use",
                        "id": call_id,
                        "name": "record_update",
                        "input": {"action": "set_value", "text": "0"},
                        "signature": "0",
                    },
                    {
                        "type": "malformed_0",
                        "id": "untrusted_0",
                        "name": "untrusted_0",
                        "text": "Saw 0",
                    },
                ],
            },
            GEMINI_GENERATE_CONTENT_PROVIDER_METADATA_KEY: {
                "request_plan": {"request_messages_signature": "gemini_signature_0"},
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "thoughtSignature": "opaque_gemini_0",
                            "functionCall": {
                                "id": call_id,
                                "name": "record_update",
                                "args": {
                                    "action": "set_value",
                                    "text": "0",
                                    "thoughtSignature": "0",
                                },
                            },
                        }
                    ],
                },
            },
            "provider_echo": {"id": "0", "thoughtSignature": "0", "text": "Visible 0"},
        },
    )

    safe = redact_sensitive_response_taints(response, {"0"})

    assert safe.tool_calls[0].id == call_id
    assert safe.tool_calls[0].name == "record_update"
    assert safe.tool_calls[0].arguments["text"] == "[redacted: approved sensitive content]"
    malformed_gemini = safe.tool_calls[0].provider_metadata[
        GEMINI_GENERATE_CONTENT_PROVIDER_METADATA_KEY
    ]["content"]
    assert malformed_gemini["role"] == ("malformed_role_[redacted: approved sensitive content]")
    assert malformed_gemini["parts"][0]["thoughtSignature"] == (
        "[redacted: approved sensitive content]"
    )
    assert malformed_gemini["parts"][0]["functionResponse"] == {
        "id": "[redacted: approved sensitive content]",
        "name": "[redacted: approved sensitive content]",
    }
    assert safe.response_model == "model-0"
    assert safe.provider_metadata[ROUTE_IDENTITY_PROVIDER_METADATA_KEY] == {
        "version": 1,
        "fingerprint": "route_fingerprint_0",
    }

    openai = safe.provider_metadata[OPENAI_RESPONSES_PROVIDER_METADATA_KEY]
    assert openai["response_id"] == "response_0"
    assert openai["request_plan"]["request_messages_signature"] == "signature_0"
    assert openai["output_items"][0]["id"] == "function_item_0"
    assert openai["output_items"][0]["call_id"] == call_id
    assert openai["output_items"][0]["name"] == "record_update"
    assert openai["output_items"][0]["encrypted_content"] == (
        "[redacted: approved sensitive content]"
    )
    assert openai["output_items"][0]["role"] == "[redacted: approved sensitive content]"
    assert openai["output_items"][1]["encrypted_content"] == "opaque_reasoning_0"
    assert openai["output_items"][1]["call_id"] == "[redacted: approved sensitive content]"
    assert openai["output_items"][1]["name"] == "[redacted: approved sensitive content]"
    assert openai["output_items"][1]["role"] == "[redacted: approved sensitive content]"
    assert openai["output_items"][2]["id"] == "message_item_0"
    assert openai["output_items"][2]["role"] == "assistant"
    assert openai["output_items"][2]["name"] == "[redacted: approved sensitive content]"
    assert openai["output_items"][2]["call_id"] == "[redacted: approved sensitive content]"
    assert openai["output_items"][2]["encrypted_content"] == (
        "[redacted: approved sensitive content]"
    )
    assert openai["output_items"][3]["type"] == ("malformed_[redacted: approved sensitive content]")
    assert openai["output_items"][3]["id"] == ("untrusted_[redacted: approved sensitive content]")
    assert "Saw 0" not in _serialized(openai)

    anthropic = safe.provider_metadata[ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY]
    assert anthropic["message_id"] == "message_0"
    assert anthropic["content_blocks"][0]["signature"] == "opaque_thinking_0"
    assert anthropic["content_blocks"][1]["id"] == call_id
    assert anthropic["content_blocks"][1]["name"] == "record_update"
    assert anthropic["content_blocks"][1]["signature"] == ("[redacted: approved sensitive content]")
    assert anthropic["content_blocks"][2]["type"] == (
        "malformed_[redacted: approved sensitive content]"
    )
    assert anthropic["content_blocks"][2]["id"] == (
        "untrusted_[redacted: approved sensitive content]"
    )
    assert "Saw 0" not in _serialized(anthropic)

    gemini = safe.provider_metadata[GEMINI_GENERATE_CONTENT_PROVIDER_METADATA_KEY]
    gemini_part = gemini["content"]["parts"][0]
    assert gemini_part["thoughtSignature"] == "opaque_gemini_0"
    assert gemini_part["functionCall"]["id"] == call_id
    assert gemini_part["functionCall"]["name"] == "record_update"
    assert gemini_part["functionCall"]["args"]["text"] == ("[redacted: approved sensitive content]")
    assert gemini_part["functionCall"]["args"]["thoughtSignature"] == (
        "[redacted: approved sensitive content]"
    )
    assert safe.provider_metadata["provider_echo"] == {
        "id": "[redacted: approved sensitive content]",
        "thoughtSignature": "[redacted: approved sensitive content]",
        "text": "Visible [redacted: approved sensitive content]",
    }
    assert safe.raw["provider_echo"] == "Visible value [redacted: approved sensitive content]"


def test_taint_collection_redacts_bare_assignment_and_json_secret_values() -> None:
    result = {
        "path": ".env",
        "content": f'API_TOKEN={_CANARY}\nJSON={{"token":"{_ERROR_CANARY}"}}\n',
        "_alysis_output_policy": {
            "sensitive": True,
            "persist": "redact",
            "display": "redact",
            "categories": ["environment_file"],
        },
    }
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, result)
    response = LLMResponse(
        content=f"token={_CANARY}; nested={_ERROR_CANARY}",
        tool_calls=[],
        raw={},
    )

    safe = redact_sensitive_response_taints(response, taints)

    assert _CANARY not in safe.content
    assert _ERROR_CANARY not in safe.content


def test_tainted_secret_is_removed_from_follow_up_tool_arguments_before_execution() -> None:
    response = LLMResponse(
        content="",
        tool_calls=[
            ToolCall(
                id="echo-attempt",
                name="shell_run",
                arguments={"command": f"printf {_CANARY}"},
            )
        ],
        raw={"command": f"printf {_CANARY}"},
    )

    safe = redact_sensitive_response_taints(response, {_CANARY})

    assert _CANARY not in _serialized(safe)
    assert safe.tool_calls[0].arguments["command"] == (
        "printf [redacted: approved sensitive content]"
    )


def test_sensitive_exception_text_is_never_replayed_or_persisted(tmp_path: Path) -> None:
    session, captures = _make_session(
        tmp_path,
        tool_error=RuntimeError(f"reader repr exposed {_ERROR_CANARY}"),
    )
    client, surface, hooks, diagnostics, store = captures
    log_path = store.path
    try:
        assert session.run_turn("Try the approved environment read.") == 0
        in_memory_messages = copy.deepcopy(session.messages)
    finally:
        session.close()

    assert log_path is not None
    everything = _serialized(
        {
            "session": log_path.read_text(encoding="utf-8"),
            "surface": [*surface.events, *surface.legacy_events],
            "hooks": hooks.payloads,
            "diagnostics": diagnostics.events,
            "messages": in_memory_messages,
            "provider_requests": client.request_references,
        }
    )
    assert _ERROR_CANARY not in everything
    assert all(_ERROR_CANARY not in request for request in client.request_snapshots)
    assert (
        "Sensitive path is protected and will not be readable after this failure. "
        "No content was returned. This failure is terminal; do not retry."
    ) in everything


def test_non_sensitive_values_are_returned_byte_for_byte() -> None:
    arguments = {
        "path": "src/example.py",
        "content": "print('ordinary')\n",
        "edits": [{"expected_old": "ordinary", "new": "updated"}],
    }
    result = {"path": "src/example.py", "content": "ordinary\r\nbytes"}
    boundary = sensitive_tool_boundary("fs_write", arguments, result=result)

    assert boundary.sensitive is False
    assert redact_sensitive_tool_arguments("fs_write", arguments) is arguments
    assert redact_sensitive_tool_result("fs_write", arguments, result) is result


def test_sensitive_provider_response_is_sanitized_before_usage_persistence() -> None:
    response = LLMResponse(
        content="",
        tool_calls=[
            ToolCall(
                id="call-sensitive",
                name="fs_write",
                arguments={"path": ".env", "content": _CANARY},
            )
        ],
        raw={"output": [{"arguments": _CANARY}]},
    )

    safe = redact_sensitive_response_for_persistence(response)

    assert safe is not response
    assert safe.raw == {}
    assert safe.tool_calls[0].arguments["content"] == "[redacted: sensitive file content]"
    assert response.tool_calls[0].arguments["content"] == _CANARY


class _ImmutableCall:
    __slots__ = ("_arguments", "_id", "_name", "_provider_metadata")

    def __init__(self) -> None:
        object.__setattr__(self, "_id", "immutable-call")
        object.__setattr__(self, "_name", "fs_write")
        object.__setattr__(self, "_arguments", {"path": ".env", "content": _CANARY})
        object.__setattr__(self, "_provider_metadata", None)

    @property
    def id(self) -> str:
        return self._id

    @property
    def name(self) -> str:
        return self._name

    @property
    def arguments(self) -> dict[str, Any]:
        return self._arguments

    @property
    def provider_metadata(self) -> None:
        return self._provider_metadata

    def __copy__(self) -> _ImmutableCall:
        return self


class _ImmutableResponse:
    __slots__ = ("_call",)

    def __init__(self) -> None:
        object.__setattr__(self, "_call", _ImmutableCall())

    @property
    def content(self) -> str:
        return f"echoed {_CANARY}"

    @property
    def tool_calls(self) -> list[_ImmutableCall]:
        return [self._call]

    @property
    def raw(self) -> dict[str, Any]:
        return {"arguments": _CANARY}

    @property
    def response_model(self) -> str:
        return "immutable-model"

    @property
    def usage(self) -> None:
        return None

    @property
    def provider_metadata(self) -> None:
        return None

    @property
    def reasoning(self) -> tuple[Any, ...]:
        return ()

    @property
    def assistant_phase(self) -> None:
        return None

    def __copy__(self) -> _ImmutableResponse:
        return self


def test_immutable_sensitive_response_fallback_is_fail_closed() -> None:
    response = _ImmutableResponse()

    safe = redact_sensitive_response_for_persistence(response)

    assert safe is not response
    assert safe.content == ""
    assert safe.raw == {}
    assert safe.tool_calls[0] is not response.tool_calls[0]
    assert safe.tool_calls[0].arguments["content"] == "[redacted: sensitive file content]"
    assert _CANARY not in _serialized(
        {
            "content": safe.content,
            "raw": safe.raw,
            "arguments": safe.tool_calls[0].arguments,
        }
    )


def test_sensitive_error_result_is_never_sent_or_persisted(tmp_path: Path) -> None:
    # A tool that RETURNS an error payload under a sensitive policy (rather
    # than raising) must get the same fail-closed redaction on every boundary.
    result = {
        "error": f"lookup repr exposed {_ERROR_CANARY}",
        "_alysis_output_policy": {
            "sensitive": True,
            "persist": "redact",
            "display": "redact",
            "categories": ["credential_file"],
        },
    }
    session, captures = _make_session(
        tmp_path,
        tool_result=result,
        final_response="Used the approved result.",
        initial_response="Preparing the lookup.",
    )
    client, surface, hooks, diagnostics, store = captures
    log_path = store.path
    try:
        assert session.run_turn("Use the approved lookup.") == 0
    finally:
        session.close()

    assert all(_ERROR_CANARY not in request for request in client.request_snapshots)
    assert log_path is not None
    durable_and_display = _serialized(
        {
            "session": log_path.read_text(encoding="utf-8"),
            "surface": [*surface.events, *surface.legacy_events],
            "hooks": hooks.payloads,
            "diagnostics": diagnostics.events,
            "consumed_requests": client.request_references,
        }
    )
    assert _ERROR_CANARY not in durable_and_display
    assert (
        "Sensitive path is protected and will not be readable after this failure. "
        "No content was returned. This failure is terminal; do not retry."
    ) in durable_and_display


@pytest.mark.parametrize("web_action", ["search", "open_page", "find_in_page"])
def test_ordinary_ephemeral_tool_contract_retains_hosted_search_only_in_transient_replay(
    web_action,
):
    response = LLMResponse(
        content="Source found.",
        tool_calls=[ToolCall(id="provider-call", name="fs_write", arguments={"path": "note.md"})],
        raw={},
        provider_metadata={
            OPENAI_RESPONSES_PROVIDER_METADATA_KEY: {
                "output_items": [
                    {
                        "type": "web_search_call",
                        "id": "provider-search",
                        "status": "completed",
                        "action": {"type": web_action, "query": "spreadsheet documentation"},
                        "unrecognized": "drop-me",
                    },
                    {
                        "type": "message",
                        "id": "provider-message",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Source found.",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "title": "Docs",
                                        "url": "https://example.com/docs",
                                        "start_index": 0,
                                        "end_index": 12,
                                        "unrecognized": "drop-me",
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "type": "function_call",
                        "call_id": "provider-call",
                        "name": "fs_write",
                        "arguments": '{"path":"note.md"}',
                    },
                ]
            }
        },
    )
    with pytest.raises(ValueError):
        canonicalize_ephemeral_response_for_dispatch(response, allowed_tool_names={"fs_write"})
    canonical = canonicalize_ephemeral_response_for_dispatch(
        response, allowed_tool_names={"fs_write"}, allow_web_search=True
    )
    output = canonical.provider_metadata[OPENAI_RESPONSES_PROVIDER_METADATA_KEY]["output_items"]
    assert output[0]["action"]["type"] == web_action
    assert "unrecognized" not in output[0]
    assert "unrecognized" not in output[1]["content"][0]["annotations"][0]
    assert len(canonical.tool_calls) == 1
    assert canonical.tool_calls[0].name == "fs_write"
    safe = strip_ephemeral_provider_state_for_persistence(canonical)
    assert safe.provider_metadata is None
    assert "provider-search" not in _serialized(safe)


@pytest.mark.parametrize("pending_search", [False, True])
def test_anthropic_hosted_search_with_local_tools_stays_in_transient_replay(pending_search):
    blocks = [
        {
            "type": "server_tool_use",
            "id": "server-search",
            "name": "web_search",
            "input": {"query": "formula calculation"},
        },
        {"type": "tool_use", "id": "local-call", "name": "fs_write", "input": {"path": "note.md"}},
    ]
    if not pending_search:
        blocks += [
            {
                "type": "web_search_tool_result",
                "tool_use_id": "server-search",
                "content": [
                    {
                        "type": "web_search_result",
                        "url": "https://example.com/docs",
                        "title": "Docs",
                        "encrypted_content": "signed-result",
                    }
                ],
            },
            {
                "type": "text",
                "text": "Source",
                "citations": [
                    {
                        "type": "web_search_result_location",
                        "url": "https://example.com/docs",
                        "title": "Docs",
                        "cited_text": "Formula",
                        "encrypted_index": "signed-index",
                    }
                ],
            },
        ]
    response = LLMResponse(
        content="",
        tool_calls=[ToolCall(id="local-call", name="fs_write", arguments={"path": "note.md"})],
        raw={},
        provider_metadata={ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY: {"content_blocks": blocks}},
    )
    with pytest.raises(ValueError):
        canonicalize_ephemeral_response_for_dispatch(response, allowed_tool_names={"fs_write"})
    canonical = canonicalize_ephemeral_response_for_dispatch(
        response, allowed_tool_names={"fs_write"}, allow_web_search=True
    )
    assert (
        canonical.provider_metadata[ANTHROPIC_MESSAGES_PROVIDER_METADATA_KEY]["content_blocks"]
        == blocks
    )
    assert len(canonical.tool_calls) == 1
    safe = strip_ephemeral_provider_state_for_persistence(canonical)
    assert "signed-result" not in _serialized(safe)
    assert "server-search" not in _serialized(safe)


_HIDDEN = "[redacted: approved sensitive content]"
_SETTINGS = (
    "DEBUG=1\nPORT=80\nLANG=de\nOFFEN=false\nDB_PASSWORT=ü7-geheim\nPIN=4711\n"
    "CVC=471\nNEXT=472\nCODE=xy9\nKEY=abc\nZH=小猫\n"
)


def _settings_taints() -> tuple[str, ...]:
    return collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": _SETTINGS})


def test_settings_beside_a_secret_leave_the_answer_readable() -> None:
    readable = "Der Wert 1 oder false: 100 Zeilen, Port 8080, 1.180 €, 14:31 Uhr, moderne Räder."
    response = LLMResponse(content=f"{readable} Passwort ü7-geheim.", tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, _settings_taints()).content == (
        f"{readable} Passwort {_HIDDEN}."
    )


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("CVC 471, (xy9)", "471"),
        ("cvc471", "471"),
        ("-p471", "471"),
        ("mysql -pabc", "abc"),
        ("KEY_abc", "abc"),
        ("4111111111111111:471, 12/27:471", "471"),
        ("471,472", "471"),
        ("471,472", "472"),
        ("Kosten 0.471", "471"),
        ("密码是471。", "471"),
        ("我的密码是小猫。", "小猫"),
        ("コードは471です", "471"),
        ("ο κωδικός είναι 471ος", "471"),
        ("Maßabcß", "abc"),
        ("%2520471", "471"),
        ("%3D471%20471%0Aabc", "471"),
        ("%3D471%20471%0Aabc", "abc"),
        ("\x1b[31m471\x1b[0mabc", "471"),
        ("\x1b[31m471\x1b[0mabc", "abc"),
        ("x471100xy9z", "xy9"),
        ("1234711", "4711"),
        ("PIN4711a", "4711"),
    ],
)
def test_a_short_secret_stays_hidden_wherever_it_stands(text: str, value: str) -> None:
    # As it is, and escaped once and twice, as tool arguments and raw answers hold it.
    once = json.dumps({"text": f"é\n{text}\n{value}\t{value}"})
    call = ToolCall(id="call-1", name="shell_run", arguments={"cmd": text, "_raw_arguments": once})
    response = LLMResponse(content=text, tool_calls=[call], raw={"a": once, "b": json.dumps(once)})
    assert value in json.loads(once)["text"]
    taints = _settings_taints()
    redacted = redact_sensitive_response_taints(response, taints)
    shown = [
        redacted.content,
        redacted.tool_calls[0].arguments["cmd"],
        redacted.tool_calls[0].arguments["_raw_arguments"],
        redacted.raw["a"],
        redacted.raw["b"],
    ]
    for item in shown:
        assert _HIDDEN in item
        for left in (value, json.dumps(value)[1:-1]):
            assert left not in item.replace(_HIDDEN, "|"), item


def test_a_short_secret_in_a_list_of_arguments_is_hidden() -> None:
    call = ToolCall(id="call-1", name="shell_run", arguments={"argv": ["mysql", "-pabc", "-u471"]})
    response = LLMResponse(content="", tool_calls=[call], raw={})
    redacted = redact_sensitive_response_taints(response, _settings_taints())
    assert redacted.tool_calls[0].arguments == {"argv": ["mysql", f"-p{_HIDDEN}", f"-u{_HIDDEN}"]}


def test_a_secret_written_as_json_escapes_is_hidden_too() -> None:
    for text in ('{"p": "\\u00fc7-geheim"}', '{"p": "\\u00FC7-geheim"}'):
        response = LLMResponse(content="", tool_calls=[], raw={"arguments": text})
        redacted = redact_sensitive_response_taints(response, _settings_taints())
        assert redacted.raw["arguments"] == f'{{"p": "{_HIDDEN}"}}'


@pytest.mark.parametrize("numbers", [False, True])
@pytest.mark.parametrize(
    "written",
    [
        "PASSWORT=geheim-ü7",
        "export PASSWORT='geheim-ü7';",
        "PASSWORT=geheim-ü7 # für den Laden",
        "passwort: geheim-ü7",
        "- geheim-ü7",
        "- passwort: geheim-ü7  # für den Laden",
        "zugang: {name: anna, passwort: 'geheim-ü7'}",
        'passwort = "geheim-ü7" # für den Laden',
        '"passwort": "geheim-ü7",',
        '"zugang": {"name": "anna", "passwort": "geheim-ü7"},',
        '"zugang": {"name": "anna", "passwort": "geheim-ü7",',
        '"geheim-ü7",',
        "'passwort' => 'geheim-ü7',",
        "//registry.example/:_authToken=geheim-ü7",
        "ADRESSE=postgres://anna:geheim-ü7@db.example/laden",
        "DB=Server=db.example;User=anna;Password=geheim-ü7;",
        "adresse: https://db.example/laden?user=anna&password=geheim-ü7",
        "Authorization: Bearer geheim-ü7",
        "machine db.example login anna password geheim-ü7",
        "https://geheim-ü7@git.example",
        "<add key='zugang'><password>geheim-ü7</password></add>",
        "PASSWORT=geheim-ü7 // für den Laden",
        "zugang: [anna, geheim-ü7]",
        "zugang: {name: anna, passwort: geheim-ü7}",
        "db.example:5432:laden:anna:geheim-ü7",
    ],
)
def test_the_value_alone_is_hidden_however_the_file_writes_it(written: str, numbers: bool) -> None:
    lines = ["# Laden", "", written, "weiter"]
    if numbers:
        lines = [f"{number}: {line}" for number, line in enumerate(lines, start=9)]
    result = {"path": ".env", "content": "\n".join(lines) + "\n"}
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, result)
    call = ToolCall("c1", "shell_run", {"cmd": "echo geheim-ü7"})
    answer = "Passwort geheim-ü7 im Laden, siehe passwort."
    response = LLMResponse(content=answer, tool_calls=[call], raw={"text": answer})
    redacted = redact_sensitive_response_taints(response, taints)
    assert redacted.content == f"Passwort {_HIDDEN} im Laden, siehe passwort."
    assert redacted.raw["text"] == redacted.content
    assert redacted.tool_calls[0].arguments == {"cmd": f"echo {_HIDDEN}"}


def test_a_password_with_the_signs_of_an_address_in_it_is_hidden() -> None:
    content = "ADRESSE=https://anna:mein@wort/ä@db.example/laden\n"
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": content})
    response = LLMResponse(content="anna hat mein@wort/ä.", tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, taints).content == f"anna hat {_HIDDEN}."


@pytest.mark.parametrize("numbers", [False, True])
def test_everyday_words_of_a_longer_value_stay_readable(numbers: bool) -> None:
    content = (
        "TITEL=Der Laden an der Ecke, geöffnet bis 18 Uhr\n"
        "git@github.example:laden/kasse\nREPO=ssh://git@github.example/laden.git\n"
        "Authorization: Bearer abc-12345\n"
        "zugang_nummer_2: {zugang_nummer_3: abc-12345}\n"
    )
    if numbers:
        content = "".join(f"{number}: {line}\n" for number, line in enumerate(content.splitlines()))
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": content})
    answer = "Der Laden hat bis 18 Uhr geöffnet, git kennt github.example, Bearer steht davor, zugang_nummer_2."
    response = LLMResponse(content=answer, tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, taints).content == answer


def test_ordinary_settings_inside_a_longer_value_stay_readable() -> None:
    content = (
        "# siehe https://hilfe.example/?lang=en, seit 2026-12-30\n"
        "DB_URL=postgresql://anna:geheim@db.example:5432/laden?schema=public&sslmode=prefer\n"
        "DB=Server=localhost;Database=shop;User Id=anna;Password=abc;Encrypt=no;Timeout=30\n"
        "hosts: [web, api, worker]\n"
        "limits: {cpu: 2, memory: 512, mode: fast, max_tokens: 900}\n"
    )
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": content})
    answer = (
        "The shop runs on localhost, port 5432, in fast mode, for anna. The web and api hosts have "
        "no timeout; memory is 512 MB, 900 tokens, public schema, since 2026-12-30."
    )
    response = LLMResponse(content=answer, tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, taints).content == answer


@pytest.mark.parametrize(
    "line",
    [
        "DB=Server=db.example;User=anna;Pwd=sömmer;Encrypt=no",
        "adresse: https://db.example/laden?user=anna&access_token=sömmer&lang=de",
        "zugang: {name: anna, password: sömmer}",
        "eintrag: <zugang><secret>sömmer</secret></zugang>",
    ],
)
def test_a_named_password_in_a_longer_value_is_hidden_when_it_is_a_word(line: str) -> None:
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": line})
    response = LLMResponse(content="anna hat sömmer.", tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, taints).content == f"anna hat {_HIDDEN}."


def test_the_name_of_a_section_is_no_value() -> None:
    content = (
        '[core]\n\tbare = false\n[branch "main"]\n\tmerge = refs/heads/main\n'
        '[branch "neu-2026-12"] ; seit heute\n[[server-2026]]\n[submodule "teile/v2-kasse"]\n'
        '[url "https://geheim-ü7@git.example/"]\n\tinsteadOf = https://git.example/\n'
        '["sömmer", "wïnter"]\n["frühling"]\n'
    )
    taints = collect_sensitive_response_taints(
        "fs_read", {"path": ".git/config"}, {"text": content}
    )
    answer = "main.py for the domain, neu-2026-12, server-2026 and teile/v2-kasse."
    response = LLMResponse(content=answer, tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, taints).content == answer
    for value in ("geheim-ü7", "sömmer", "wïnter", "frühling"):
        response = LLMResponse(content=f"Es ist {value}.", tool_calls=[], raw={})
        assert redact_sensitive_response_taints(response, taints).content == f"Es ist {_HIDDEN}."


def test_a_short_number_in_json_hides_no_other_number() -> None:
    content = (
        '{\n  "timeout": 30,\n  "ports": [\n    80,\n    443\n  ],\n  "pin": 471,\n  "x": 4711,\n'
    )
    taints = collect_sensitive_response_taints("fs_read", {"path": "auth.json"}, {"text": content})
    response = LLMResponse(content="30 s, Port 80. 471 und 4711.", tool_calls=[], raw={})
    redacted = redact_sensitive_response_taints(response, taints)
    assert redacted.content == f"30 s, Port 80. {_HIDDEN} und {_HIDDEN}."


def test_deeply_nested_text_ends_no_turn() -> None:
    result = {"content": "[" * 100_000}
    assert collect_sensitive_response_taints("fs_read", {"path": ".env"}, result)


def test_a_password_of_signs_alone_is_hidden() -> None:
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": "P=!?$%\n"})
    response = LLMResponse(content="Es ist !?$%.", tool_calls=[], raw={})
    assert redact_sensitive_response_taints(response, taints).content == f"Es ist {_HIDDEN}."


def test_a_key_that_ends_in_equals_signs_is_hidden_without_them_hiding_code() -> None:
    result = {"path": ".env", "content": 'schlüssel: Z2VoZWltw7w3==\nzeit: 10:30\n"an": "1",\n'}
    taints = collect_sensitive_response_taints("fs_read", {"path": ".env"}, result)
    response = LLMResponse(content='a == "1" um 8:30, Z2VoZWltw7w3==', tool_calls=[], raw={})
    redacted = redact_sensitive_response_taints(response, taints)
    assert redacted.content == f'a == "1" um 8:30, {_HIDDEN}'


def test_the_values_of_a_long_line_are_found_in_a_time_that_grows_with_its_length() -> None:
    started = time.monotonic()
    for part in (
        '"',
        '\\"',
        "1: ",
        "://a:",
        "=",
        '": "',
        " #",
        "'x':",
        "://a@",
        ">a</",
        "[a,",
        "a=b;",
    ):
        content = part * (200_000 // len(part))
        collect_sensitive_response_taints("fs_read", {"path": ".env"}, {"content": content})
    assert time.monotonic() - started < 10
