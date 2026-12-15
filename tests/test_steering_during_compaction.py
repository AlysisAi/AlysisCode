"""Offline regression for user steering accepted while compaction is running."""

from __future__ import annotations

import json
import socket
from copy import deepcopy
from functools import lru_cache
from typing import Any

import pytest

from alysis_code import token_budget
from alysis_code.agent.session import create_session
from alysis_code.agent.steering import build_steer_messages
from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMError, LLMResponse
from alysis_code.surface.noop_surface import NoopSurface


class MainClient:
    temperature = 0.0

    def __init__(self, model: str, *, refuse_first: bool, correction: str):
        self.model = model
        self.refuse_first = refuse_first
        self.expected_message = next(iter(build_steer_messages([correction])), None)
        self.requests: list[list[dict[str, Any]]] = []

    def chat(self, *, messages, **kwargs):
        self.requests.append(deepcopy(messages))
        if self.refuse_first and len(self.requests) == 1:
            raise LLMError("maximum context length exceeded")
        content = (
            "I applied the correction."
            if self.expected_message in messages
            else "I finished the original task."
        )
        return LLMResponse(content=content, tool_calls=[], raw={})


class CompactorClient:
    model = "offline-compact"
    temperature = 0.0

    def __init__(self, *, correction: str, fail_first: bool):
        self.correction = correction
        self.fail_first = fail_first
        self.deliver = None
        self.calls = 0

    def chat(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            # A synchronous callback pins the interleaving without timing or
            # threads. The compactor has received its request, the main model
            # has yet to receive its post-compaction request, and the worker
            # will return to the same step after this call.
            assert self.deliver is not None
            self.deliver(self.correction)
            if self.fail_first:
                raise LLMError("temporary compactor failure")
        return LLMResponse(
            content=json.dumps({"goal": "Earlier discussion about an unrelated item."}),
            tool_calls=[],
            raw={},
        )


@pytest.mark.parametrize(
    ("overflow", "instruction", "correction", "model"),
    [
        (
            False,
            "Give the status of the draft, with the original budget noted.",
            "Correction: omit the budget and keep the draft status.",
            "offline-primary",
        ),
        (
            True,
            "Συνόψισε την κατάσταση της παράδοσης, με ημερομηνία.",
            "Διόρθωση: κράτησε την κατάσταση της παράδοσης και παράλειψε την ημερομηνία.",
            "offline-secondary",
        ),
        (True, "Finish the original task.", "", "offline-base"),
        (True, "Finish the original task.", "oversize", "offline-large"),
    ],
    ids=[
        "proactive-after-transient-compactor-error",
        "provider-overflow-retry",
        "base",
        "oversize",
    ],
)
def test_steering_during_compaction_reaches_same_turn(
    tmp_path, monkeypatch, overflow, instruction, correction, model
):
    def deny_network(*args, **kwargs):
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

    main = MainClient(model, refuse_first=overflow, correction=correction)
    compactor = CompactorClient(correction=correction, fail_first=not overflow)
    session = create_session(
        cfg=AppConfig(
            model=model,
            routing_mode="code_only",
            stream=False,
            skills_enabled=False,
            extra_fields={
                "compaction": {
                    "recent_user_turns_to_keep": 1,
                    "trigger_ratio": 0.70,
                    "target_ratio": 0.55,
                    "cache_aware_compaction": False,
                    "execution_min_removable_tokens": 64,
                },
                "model_metadata_overrides": {
                    "default": {
                        "context_window_tokens": (
                            30_000 if correction in {"", "oversize"} else 60_000
                        )
                        if overflow
                        else 23_000,
                        "max_output_tokens": 1_000,
                        "supports_tool_calling": False,
                    },
                },
            },
        ),
        root=root,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=False,
        client_override=main,
        compactor_client_override=compactor,
        session_log_dir_override=tmp_path / "sessions",
        hooks_enabled=False,
        tools_override={},
        surface=NoopSurface(),
        enable_tool_output_offload=False,
        verification_enabled=False,
        subagents_enabled=False,
        local_commands=False,
    )
    try:
        session.messages.extend(
            [
                {"role": "user", "content": "Review the older discussion."},
                {
                    "role": "assistant",
                    "content": "Earlier unrelated discussion. "
                    * (500 if correction in {"", "oversize"} else 3_000),
                },
            ]
        )
        notes = (
            [str(i) + " z!" * 1330 for i in range(16)]
            if correction == "oversize"
            else [correction]
            if correction
            else []
        )

        def enqueue(_):
            for note in notes:
                session.steer_inbox.send(note)

        compactor.deliver = enqueue
        assert session.run_turn(instruction) == 0
        events = session.store.events_snapshot()
        kinds = [event["type"] for event in events]
        assert "conversation_summary_updated" in kinds
        assert ("context_overflow_recovered" in kinds) == overflow
        warning_types = {
            event["payload"]["warning"] for event in events if event["type"] == "compaction_warning"
        }
        assert ("compactor_llm_error" in warning_types) == (not overflow)
        assert compactor.calls == (1 if overflow else 2)
        assert len(main.requests) == (2 if overflow else 1)

        request = main.requests[-1]
        final = next(event["payload"]["content"] for event in events if event["type"] == "final")
        assert any(message.get("content") == instruction for message in request)
        if correction in {"", "oversize"}:
            assert final == "I finished the original task."
            assert "steer_message_delivered" not in kinds
            assert session.steer_inbox.drain() == notes
            assert session.steer_inbox.drain() == []
            replayed = _load_chat_resume_messages(session.store.path)
            for message in build_steer_messages(notes):
                assert message not in request and message not in replayed
            return
        assert request.count(main.expected_message) == 1, (
            f"Correction missing from the post-compaction request, "
            f"{session.steer_inbox.pending_count()} correction(s) pending, final reply {final!r}"
        )
        assert session.steer_inbox.pending_count() == 0
        assert kinds.count("steer_message_delivered") == 1
        assert kinds.index("conversation_summary_updated") < kinds.index("steer_message_delivered")
        assert kinds.index("steer_message_delivered") < kinds.index("final")
        assert final == "I applied the correction."
        replayed = _load_chat_resume_messages(session.store.path)
        assert replayed.count(main.expected_message) == 1
    finally:
        session.close()
