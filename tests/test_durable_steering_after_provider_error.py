"""Steering committed to conversation history is not returned to its inbox."""

from __future__ import annotations

import socket
from copy import deepcopy
from functools import lru_cache
from types import SimpleNamespace

import pytest

from alysis_code import token_budget
from alysis_code.agent.session import create_session
from alysis_code.agent.steering import build_steer_messages, steer_inbox_for
from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages
from alysis_code.config import AppConfig
from alysis_code.ide.stdio_bridge import _hold_unread_steers
from alysis_code.llm.types import LLMError, LLMResponse
from alysis_code.surface.noop_surface import NoopSurface


@pytest.mark.parametrize("concurrent_note", [None, "Use the existing test project."])
def test_failed_dispatch_preserves_delivered_note_once(tmp_path, monkeypatch, concurrent_note):
    def deny_network(*_args, **_kwargs):
        raise AssertionError("This regression is offline")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path / "tokenizer"))
    # Accidental offline fallback must not persist in the suite-wide token cache.
    monkeypatch.setattr(
        token_budget,
        "_token_encoder",
        lru_cache(maxsize=1)(token_budget._token_encoder.__wrapped__),
    )
    root = tmp_path / "workspace"
    root.mkdir()

    correction = "Use the standard-library suite, not a new dependency."
    note = build_steer_messages([correction])[0]
    requests = []

    class TransientClient:
        model = "offline-steering"
        temperature = 0.0

        def chat(self, *, messages, **_kwargs):
            requests.append(deepcopy(messages))
            if len(requests) == 1:
                if concurrent_note is not None:
                    inbox.send(concurrent_note)
                raise LLMError("scripted provider failure")
            return LLMResponse(content="Done.", tool_calls=[], raw={})

    session = create_session(
        cfg=AppConfig(
            model=TransientClient.model,
            routing_mode="code_only",
            stream=False,
            skills_enabled=False,
            extra_fields={
                "model_metadata_overrides": {
                    "default": {"context_window_tokens": 16_384, "max_output_tokens": 512}
                }
            },
        ),
        root=root,
        mode="auto",
        yes=True,
        no_log=False,
        max_steps=2,
        client_override=TransientClient(),
        session_log_dir_override=tmp_path / "sessions",
        enable_compaction=False,
        enable_tool_output_offload=False,
        enable_conversation_summarization=False,
        hooks_enabled=False,
        tools_override={},
        surface=NoopSurface(),
        verification_enabled=False,
        subagents_enabled=False,
        local_commands=False,
    )
    try:
        inbox = steer_inbox_for(session, create=True)
        assert inbox is not None
        inbox.send(correction)
        with pytest.raises(LLMError, match="scripted provider failure"):
            session.run_turn("Run the project checks.")
        assert inbox.pending_count() == int(concurrent_note is not None)
        assert requests[0].count(note) == session.messages.count(note) == 1
        assert _load_chat_resume_messages(session.store.path).count(note) == 1

        bridge_session = SimpleNamespace(agent_session=session, unread_steers=[])
        _hold_unread_steers(bridge_session)
        assert bridge_session.unread_steers == ([concurrent_note] if concurrent_note else [])
        assert session.run_turn("Retry the same request.") == 0
        assert len(requests) == 2
        assert requests[1].count(note) == 1
        if concurrent_note is not None:
            newer = build_steer_messages([concurrent_note])[0]
            assert newer not in requests[1]
            assert newer not in _load_chat_resume_messages(session.store.path)
        assert inbox.pending_count() == 0
        assert _load_chat_resume_messages(session.store.path).count(note) == 1
        delivered = [
            text
            for event in session.store.events_snapshot()
            if event["type"] == "steer_message_delivered"
            for text in event["payload"]["messages"]
        ]
        assert delivered == [correction]
    finally:
        session.close()
