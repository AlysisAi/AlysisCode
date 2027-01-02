"""A chat opened again knows which programs it had started no longer run.

Background commands end with their engine and previews with the computer, while the chat's own
results still read as if both ran. The next request has to say so, on every way a chat is opened.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from test_acp_session_load import _Model
from test_acp_session_load import workspace as _workspace_fixture
from test_lifecycle_desktop_resume_memory import NEXT_MESSAGE, SAVED_SESSION, _Desktop
from test_session_reopen import _session

from alysis_code.agent.ended_programs import (
    ended_programs_note,
    is_ended_programs_note,
    tell_ended_programs,
)
from alysis_code.config import AppConfig
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_reopen import reopen_session
from alysis_code.surface import ApprovalDecision, NoopSurface

workspace = _workspace_fixture

SERVE = "python -m http.server 8123 --directory σελίδα"
ADDRESS = "http://localhost:8124/"


def _call(tool: str, arguments: dict[str, Any], result: dict[str, Any], call_id: str) -> list:
    return [
        (
            "assistant_message",
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": tool, "arguments": json.dumps(arguments)},
                        }
                    ],
                }
            },
        ),
        ("tool_call", {"name": tool, "arguments": arguments, "tool_call_id": call_id}),
        ("tool_result", {"name": tool, "result": result, "tool_call_id": call_id}),
    ]


def _command(command: str, process_id: str) -> list:
    return _call(
        "shell_background",
        {"cmd": command},
        {"process_id": process_id, "status": "running"},
        f"start-{process_id}",
    )


def _preview(folder: str, service_id: str, address: str = ADDRESS) -> list:
    return _call(
        "workspace_preview_start",
        {"cwd": folder},
        {"service_id": service_id, "status": "running", "preview_url": address},
        f"start-{service_id}",
    )


def _events(*parts: list) -> list[dict[str, Any]]:
    return [{"type": kind, "payload": payload} for part in parts for kind, payload in part]


def _note(*parts: list, running: tuple[str, ...] = (), own: tuple[str, ...] = ()) -> str | None:
    return ended_programs_note(
        _events(*parts), preview_running=running.__contains__, known_commands=own
    )


def _save(root: Path, *parts: list) -> None:
    first = _session(root, SAVED_SESSION, _Model("Εντάξει."))
    try:
        first.store.append("user_message", {"content": "Άνοιξε τη σελίδα μου."})
        for part in parts:
            for kind, payload in part:
                first.store.append(kind, payload)
    finally:
        first.close()


def _notes(messages: list[dict]) -> list[str]:
    return [m["content"] for m in messages if str(m.get("content")).startswith("<ended_programs>")]


@pytest.mark.parametrize("same_session", [True, False])
def test_the_app_tells_the_model_before_the_next_message(workspace, monkeypatch, same_session):
    _save(workspace, _command(SERVE, "aa11"), _preview("σελίδα", "svc_1"))
    desktop = _Desktop(workspace, monkeypatch)
    try:
        session_id, _ = desktop.resume(same_session=same_session)
        request = desktop.send_next(session_id)
    finally:
        desktop.close()

    (note,) = _notes(request)
    assert SERVE in note and ADDRESS in note
    order = [str(m.get("content")) for m in request]
    last_result = max(i for i, m in enumerate(request) if m.get("role") == "tool")
    assert last_result < order.index(note) < order.index(NEXT_MESSAGE)


def test_a_chat_opened_again_and_again_holds_one_note_and_never_shows_it(workspace, monkeypatch):
    _save(workspace, _command(SERVE, "aa11"))
    for _ in range(3):
        desktop = _Desktop(workspace, monkeypatch)
        try:
            session_id, _ = desktop.resume(same_session=True, emit_history=True)
            request = desktop.send_next(session_id)
            shown = desktop.shown()
        finally:
            desktop.close()
        assert len(_notes(request)) == 1
        assert not [text for _, text in shown if "ended_programs" in text]


def test_a_reopened_session_is_told_too(workspace):
    _save(workspace, _command(SERVE, "aa11"))
    again = _session(workspace, SAVED_SESSION, _Model("Εντάξει."))
    try:
        reopen_session(again)
        assert is_ended_programs_note(again.messages[-1])
        assert SERVE in again.messages[-1]["content"]
    finally:
        again.close()


def test_the_terminal_is_told_too(workspace, monkeypatch):
    from alysis_code import cli as cli_mod

    _save(workspace, _command(SERVE, "aa11"))
    monkeypatch.setattr(
        "alysis_code.agent.session._make_session_llm_client", lambda **_: _Model("Εντάξει.")
    )
    current = _session(workspace, "current", _Model("Εντάξει."))
    try:
        ok, message, _ = cli_mod._resume_chat_session(
            session=current, target_session_id=SAVED_SESSION
        )
        assert ok, message
        assert is_ended_programs_note(current.messages[-1])
        assert SERVE in current.messages[-1]["content"]
    finally:
        current.close()


def test_programs_really_started_by_the_tools_are_known_after_the_engine_ended(tmp_path):
    """The note is built from what the tools write to the log, so they write it here."""
    site = tmp_path / "σελίδα"
    site.mkdir()
    (site / "index.html").write_text("<h1>Γεια</h1>", encoding="utf-8")
    # The same words in every shell the tool uses.
    command = "sleep 60"
    calls = [
        ToolCall(id="one", name="shell_background", arguments={"cmd": command}),
        ToolCall(id="two", name="workspace_preview_start", arguments={"cwd": "σελίδα"}),
    ]

    class _Person(NoopSurface):
        def request_approval(self, request: Any) -> ApprovalDecision:
            return ApprovalDecision(allow=True)

    class _Starts(_Model):
        def chat(self, *, messages, **_kwargs):
            if calls:
                return LLMResponse(content="", tool_calls=[calls.pop(0)], raw={})
            return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})

    def engine():
        from alysis_code.agent.session import create_session

        with patch(
            "alysis_code.agent.session._make_session_llm_client", return_value=_Starts("Έτοιμο.")
        ):
            return create_session(
                cfg=AppConfig(
                    model="test-model", stream=False, routing_mode="code_only", skills_enabled=False
                ),
                root=tmp_path,
                mode="review",
                yes=False,
                max_steps=6,
                no_log=False,
                surface=_Person(),
                runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
                non_interactive=False,
                verification_enabled=False,
                subagents_enabled=False,
                api_key_override="test-key",
                session_log_dir_override=tmp_path / "sessions",
                session_id_override="chat-α",
            )

    first = engine()
    first.run_turn("Ξεκίνα τα.")
    (preview,) = first.durable_service_manager.started_previews()
    try:
        assert len(first.terminal_manager.list()) == 1
        first.close()
        second = engine()
        reopen_session(second)
        note = second.messages[-1]["content"]
        second.close()
        # The preview has a process of its own and goes on without the engine.
        assert command in note
        assert "preview of" not in note
    finally:
        first.durable_service_manager.stop(preview["service_id"])

    log = Path(first.store.path)
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    gone = ended_programs_note(events, preview_running=lambda _: False)
    assert f"preview of the folder σελίδα at {preview['address']}" in gone


def test_only_what_the_chat_still_takes_for_running_is_named():
    assert _note() is None
    assert _note(_command(SERVE, "aa11"), own=("aa11",)) is None
    assert _note(_preview("σελίδα", "svc_1"), running=("svc_1",)) is None
    for tool in ("shell_kill", "shell_wait", "shell_output"):
        ended = {"process_id": "aa11", "status": "exited"}
        assert _note(_command(SERVE, "aa11"), _call(tool, {}, ended, "later")) is None
    stopped = _call("shell_service_stop", {}, {"service_id": "svc_1", "status": "stopped"}, "later")
    assert _note(_preview("σελίδα", "svc_1"), stopped) is None
    listed = {"processes": [{"process_id": "aa11", "status": "exited"}]}
    assert _note(_command(SERVE, "aa11"), _call("shell_list", {}, listed, "later")) is None
    failed = _call("shell_background", {"cmd": SERVE}, {"error": "Tool failed"}, "none")
    assert _note(failed) is None


def test_a_cleared_conversation_takes_its_programs_with_it():
    assert _note(_command(SERVE, "aa11"), [("conversation_cleared", {})]) is None


def test_an_address_that_a_running_preview_has_now_is_not_called_dead():
    note = _note(_preview("παλιά", "svc_1"), _preview("νέα", "svc_2"), running=("svc_2",))
    assert "παλιά" in note
    assert "νέα" not in note and ADDRESS not in note


def test_a_long_chat_names_the_latest_and_counts_the_others():
    note = _note(*(_command(f"serve-{n} " + "λ" * 400, f"id{n}") for n in range(12)))
    assert "serve-11 " in note and "serve-7 " in note
    assert "serve-6 " not in note
    assert "7 started before these" in note
    assert len(note) < 1_500


def test_a_secret_in_a_command_stays_out_of_the_note():
    secret = "sk-proj-" + "a1B2c3D4" * 5
    note = _note(_command(f"OPENAI_API_KEY={secret} npm start", "aa11"))
    assert "npm start" in note and secret not in note


def test_a_person_s_own_words_that_look_like_the_note_stay():
    class _Session:
        messages = [{"role": "user", "content": "<ended_programs> τι είναι αυτό;"}]

    tell_ended_programs(_Session, [])
    assert len(_Session.messages) == 1
