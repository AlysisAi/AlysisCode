"""A session created again under a saved session's id continues its conversation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_reopen import reopen_session, saved_session_log
from alysis_code.surface import NoopSurface


class _Client:
    temperature = 0.2

    def __init__(self, model: str, reply: str) -> None:
        self.model = model
        self.reply = reply
        self.requests: list[list[dict]] = []

    def chat(self, *, messages, **_kwargs):
        self.requests.append(json.loads(json.dumps(messages)))
        return LLMResponse(content=self.reply, tool_calls=[], raw={})


def _session(root: Path, session_id: str, client: _Client):
    from alysis_code.agent.session import create_session

    with patch("alysis_code.agent.session._make_session_llm_client", return_value=client):
        return create_session(
            cfg=AppConfig(
                model=client.model, stream=False, routing_mode="code_only", skills_enabled=False
            ),
            root=root,
            mode="readonly",
            yes=False,
            max_steps=4,
            no_log=False,
            surface=NoopSurface(),
            runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
            non_interactive=True,
            verification_enabled=False,
            subagents_enabled=False,
            api_key_override="test-key",
            session_log_dir_override=root / "sessions",
            session_id_override=session_id,
        )


def _contents(messages: list[dict]) -> list[str]:
    return [str(message.get("content") or "") for message in messages]


def test_a_reopened_session_sees_its_whole_conversation_and_writes_on_in_its_own_log(
    tmp_path: Path,
) -> None:
    long_note = ("Σημείωση. " * 4000).strip()  # well past what a 24 KB replay keeps
    first = _session(tmp_path, "owl-ada", _Client("model-a", "Θα το θυμάμαι."))
    try:
        assert first.run_turn("Ο κωδικός της πόρτας είναι 4417-Ω.") == 0
        assert first.run_turn(long_note) == 0
        log = Path(first.store.path)
    finally:
        first.close()

    assert saved_session_log(tmp_path / "sessions", "owl-ada") == log.resolve()
    assert saved_session_log(tmp_path / "sessions", "owl-nobody") is None
    assert saved_session_log(tmp_path / "sessions", "../owl-ada") is None

    client = _Client("model-b", "4417-Ω")
    second = _session(tmp_path, "owl-ada", client)
    try:
        reopened = reopen_session(second)
        assert second.run_turn("Ποιος είναι ο κωδικός της πόρτας;") == 0
        assert Path(second.store.path) == log
    finally:
        second.close()

    seen = _contents(client.requests[-1])
    assert "Ο κωδικός της πόρτας είναι 4417-Ω." in seen
    assert long_note in seen
    asked = [m["content"] for m in client.requests[-1] if m["role"] == "user"]
    assert asked[-1] == "Ποιος είναι ο κωδικός της πόρτας;"
    assert reopened.model_messages == 4
    assert [m["role"] for m in reopened.transcript] == ["user", "assistant"] * 2
    notes = [
        json.loads(line)["payload"]
        for line in log.read_text(encoding="utf-8").splitlines()
        if '"session_reopened"' in line
    ]
    assert notes and notes[0]["loaded_messages"] == 4


def test_a_reopened_session_keeps_its_summary_not_what_the_summary_replaced(
    tmp_path: Path,
) -> None:
    first = _session(tmp_path, "owl-bo", _Client("model-a", "Noted."))
    try:
        assert first.run_turn("The launch moved to Thursday.") == 0
        assert first.run_turn("Old detail that the summary replaced.") == 0
        compactor = first.conversation_compactor
        assert compactor is not None
        # What a summary leaves: the kept tail as the model's view, and the summary on disk.
        first.store.append(
            "conversation_summary_updated",
            {
                "active_conversation_messages": [
                    {"role": "user", "content": "Kept: the launch is on Thursday."},
                    {"role": "assistant", "content": "Kept and noted."},
                ]
            },
        )
        compactor.summary_path.parent.mkdir(parents=True, exist_ok=True)
        compactor.summary_path.write_text(
            json.dumps({"goal": "Plan the launch", "decisions": ["Launch on Thursday"]}),
            encoding="utf-8",
        )
    finally:
        first.close()

    client = _Client("model-a", "Thursday.")
    second = _session(tmp_path, "owl-bo", client)
    try:
        reopened = reopen_session(second)
        assert second.run_turn("When is the launch?") == 0
    finally:
        second.close()

    seen = "\n".join(_contents(client.requests[-1]))
    assert "Kept: the launch is on Thursday." in seen
    assert "Launch on Thursday" in seen  # the summary is part of the conversation again
    assert "Old detail that the summary replaced." not in seen
    # The person's view of the conversation still has everything that was said.
    shown = _contents(reopened.transcript)
    assert "Old detail that the summary replaced." in shown
    assert "Kept: the launch is on Thursday." not in shown


class _RouteClient(_Client):
    """A client on one exact route that returns reasoning state stamped for it, as real ones do."""

    def __init__(self, model: str, reply: str, session_id: str) -> None:
        from alysis_code.llm.metadata import (
            build_provider_route_identity,
            credential_scope_fingerprint,
        )

        super().__init__(model, reply)
        self.route_identity = build_provider_route_identity(
            protocol="openai_responses",
            base_url="https://gateway.example/v1",
            provider_key="fixture",
            model=model,
            credential_scope=credential_scope_fingerprint("test-key"),
            session_scope=credential_scope_fingerprint(session_id),
        )

    def chat(self, *, messages, **kwargs):
        from alysis_code.llm.metadata import stamp_provider_metadata_for_route

        super().chat(messages=messages, **kwargs)
        turn = len(self.requests)
        state = {
            "openai_responses": {
                "reasoning": [
                    {"type": "reasoning", "id": f"rs_{turn}", "encrypted_content": f"opaque-{turn}"}
                ]
            }
        }
        return LLMResponse(
            content=self.reply,
            tool_calls=[],
            raw={},
            provider_metadata=stamp_provider_metadata_for_route(state, self.route_identity),
        )


def _earlier(request: list[dict]) -> list[dict]:
    """A request's conversation before its last user message, without system text."""
    last = max(i for i, m in enumerate(request) if m.get("role") == "user")
    return [m for m in request[:last] if m.get("role") not in {"system", "developer"}]


def test_a_session_reopened_on_its_own_route_sends_its_earlier_messages_as_the_live_one_did(
    tmp_path: Path,
) -> None:
    from alysis_code.llm.metadata import PROVIDER_METADATA_KEY

    words = ["Guarda esto: la reunión es el jueves.", "¿Cuándo es la reunión?"]
    live_client = _RouteClient("model-a", "El jueves.", "owl-live")
    live = _session(tmp_path, "owl-live", live_client)
    try:
        assert live.run_turn(words[0]) == 0
        assert live.run_turn(words[1]) == 0
    finally:
        live.close()
    live_earlier = _earlier(live_client.requests[-1])
    assert any(PROVIDER_METADATA_KEY in m for m in live_earlier)

    first = _session(tmp_path, "owl-ada", _RouteClient("model-a", "El jueves.", "owl-ada"))
    try:
        assert first.run_turn(words[0]) == 0
    finally:
        first.close()
    client = _RouteClient("model-a", "El jueves.", "owl-ada")
    second = _session(tmp_path, "owl-ada", client)
    try:
        reopen_session(second)
        assert second.run_turn(words[1]) == 0
    finally:
        second.close()
    earlier = _earlier(client.requests[-1])

    def comparable(messages: list[dict]) -> list[tuple]:
        # Session blocks name each session's own notes folder; the conversation is what matters.
        return [
            (
                m.get("role"),
                m.get("content"),
                (m.get(PROVIDER_METADATA_KEY) or {}).get("openai_responses"),
            )
            for m in messages
            if m.get("role") == "assistant" or m.get("content") in words
        ]

    # The reasoning the model produced comes back with the message it belongs to, so the request
    # carries the same earlier conversation as a session that never closed.
    assert comparable(earlier) == comparable(live_earlier)
    stamps = [
        m[PROVIDER_METADATA_KEY]["_route_identity"] for m in earlier if PROVIDER_METADATA_KEY in m
    ]
    assert stamps == [client.route_identity.as_metadata()]


def test_provider_state_without_a_route_stamp_does_not_come_back(tmp_path: Path) -> None:
    from alysis_code.llm.metadata import PROVIDER_METADATA_KEY
    from alysis_code.session_reopen import _route_bound_provider_state

    legacy = {
        "role": "assistant",
        "content": "Hecho.",
        PROVIDER_METADATA_KEY: {"openai_responses": {"reasoning": [{"id": "rs_old"}]}},
        "reasoning_content": "viejo",
    }
    stamped = {
        "role": "assistant",
        "content": "済み。",
        PROVIDER_METADATA_KEY: {
            "openai_responses": {"reasoning": [{"id": "rs_new"}]},
            "_route_identity": {"version": 1, "fingerprint": "f"},
        },
    }
    kept = _route_bound_provider_state([{"role": "user", "content": "hola"}, legacy, stamped])
    assert kept[1] == {"role": "assistant", "content": "Hecho."}
    assert kept[2][PROVIDER_METADATA_KEY] == stamped[PROVIDER_METADATA_KEY]
    assert legacy[PROVIDER_METADATA_KEY]  # the log's own copy is left as it was
