"""What the plan adds to a request goes after everything else, on every provider route.

R3: the turn-start line and the reminder are added at the very end of a request, as user-role
text, and never kept. So with and without them, every byte before the newest user message is
the same, the system prompt included: a provider that moves system messages into its system
prompt (Anthropic) must not find one here.

The session is real and so are the provider adapters (OpenAI-compatible chat completions and
Anthropic Messages); only their HTTP goes to a script. The plan is in Greek and must come back
from the provider, reach the engine and go out again exactly as written.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from alysis_code.agent.plan_tool import PLAN_TOOL_ENV, PLAN_TOOL_NAME
from alysis_code.agent.plan_wiring import PlanWiring
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.provider_limits import ProviderRetrySettings
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.surface import NoopSurface

ASK = "Διόρθωσε τον αναλυτή ημερομηνιών."
LATER = "Και κράτα τα αρχεία καταγραφής όπως είναι."
STEPS = ("Διάβασε τον αναλυτή ημερομηνιών", "Πρόσθεσε δοκιμές για UTC")
REQUIREMENT = "Η μορφή εξόδου μένει ίδια — «χωρίς» αλλαγές"
PLAN_ARGS = {
    "items": [{"text": STEPS[0], "status": "in_progress"}, {"text": STEPS[1]}],
    "constraints": [REQUIREMENT],
}
TURN_LINE = (
    f"Plan revision 1: 0 of 2 steps done. In progress: 1 {STEPS[0]}. "
    "If this message changes the task, update the plan."
)
REMINDER_ROUNDS = 8
SCRIPT = (
    ("call", PLAN_TOOL_NAME, PLAN_ARGS, "plan-1"),
    ("text", "Ξεκίνησα."),
    # The second turn answers at once; the third reads until the reminder is due.
    ("text", "Εντάξει."),
    *(("call", "fs_read", {"path": "notes.txt"}, f"read-{i}") for i in range(REMINDER_ROUNDS)),
    ("text", "Τελείωσα."),
)


@pytest.fixture(autouse=True)
def _setting_from_config_only(monkeypatch):
    monkeypatch.delenv(PLAN_TOOL_ENV, raising=False)


class _Provider:
    """A real adapter client whose HTTP goes to ``SCRIPT``; keeps each request body."""

    def __init__(self, route: str) -> None:
        self.route = route
        self.script = list(SCRIPT)
        self.bodies: list[dict] = []
        transport = httpx.MockTransport(self._handle)
        if route == "anthropic":
            self.client = AnthropicMessagesClient(
                base_url="https://api.anthropic.com/v1",
                api_key="test-key",
                model="claude-sonnet-4-6",
                transport=transport,
            )
        else:
            self.client = OpenAICompatClient(
                base_url="https://example.invalid/v1",
                api_key="test-key",
                model="test-model",
                transport=transport,
                provider_retry_settings=ProviderRetrySettings(max_retries=0),
            )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert not body.get("stream"), "the scripted session asks without streaming"
        self.bodies.append(body)
        step = self.script.pop(0) if self.script else ("text", "Εντάξει.")
        return httpx.Response(200, json=self._reply(step, len(self.bodies)))

    def _reply(self, step: tuple, index: int) -> dict:
        kind, *rest = step
        if self.route == "anthropic":
            if kind == "call":
                name, arguments, call_id = rest
                content = [{"type": "tool_use", "id": call_id, "name": name, "input": arguments}]
                stop = "tool_use"
            else:
                content, stop = [{"type": "text", "text": rest[0]}], "end_turn"
            return {
                "id": f"msg_{index}",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": content,
                "stop_reason": stop,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        if kind == "call":
            name, arguments, call_id = rest
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(arguments, ensure_ascii=False),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message, finish = {"role": "assistant", "content": rest[0]}, "stop"
        return {
            "id": f"chatcmpl-{index}",
            "object": "chat.completion",
            "model": "test-model",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }


def _run(root: Path, logs: Path, route: str) -> tuple[_Provider, object]:
    from alysis_code.agent.session import create_session

    provider = _Provider(route)
    with patch("alysis_code.agent.session._make_session_llm_client", return_value=provider.client):
        session = create_session(
            cfg=AppConfig(
                model=provider.client.model,
                stream=False,
                routing_mode="code_only",
                skills_enabled=False,
                plan_tool_enabled=True,
            ),
            root=root,
            mode="readonly",
            yes=False,
            max_steps=24,
            no_log=False,
            surface=NoopSurface(),
            runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
            non_interactive=True,
            verification_enabled=False,
            subagents_enabled=False,
            api_key_override="test-key",
            session_log_dir_override=logs,
            session_id_override="plan-route",
        )
    try:
        for text in (ASK, LATER, "Συνέχισε."):
            assert session.run_turn(text) == 0
        state = session.plan_wiring.store.state
    finally:
        session.close()
    return provider, state


def _messages(body: dict) -> list[dict]:
    return body["messages"]


def _newest_user_index(messages: list[dict]) -> int:
    return max(i for i, m in enumerate(messages) if m.get("role") == "user")


def _outside_messages(body: dict) -> dict:
    return {key: value for key, value in body.items() if key != "messages"}


def _newest(body: dict) -> list[dict]:
    """The newest user message, and an instruction of the app that follows it."""
    return _messages(body)[_newest_user_index(_messages(body)) :]


def _sent_plan_arguments(body: dict, route: str) -> dict:
    """The arguments of the plan call as the request sends it back in the history."""
    for message in _messages(body):
        if route == "anthropic":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    if block["name"] == PLAN_TOOL_NAME:
                        return block["input"]
        for call in message.get("tool_calls") or []:
            if call["function"]["name"] == PLAN_TOOL_NAME:
                return json.loads(call["function"]["arguments"])
    raise AssertionError("the request does not carry the plan call")


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@pytest.mark.parametrize("route", ["openai_compatible", "anthropic"])
def test_plan_additions_come_after_every_byte_of_the_request_before_them(
    tmp_path, monkeypatch, route
):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "notes.txt").write_text("μία γραμμή\n", encoding="utf-8")
    with_plan, state = _run(root, tmp_path / "logs-a", route)
    with monkeypatch.context() as patched:
        patched.setattr(PlanWiring, "request_suffix", lambda _self, request: request)
        without, _ = _run(root, tmp_path / "logs-b", route)

    assert len(with_plan.bodies) == len(without.bodies) == len(SCRIPT)
    added_to = []
    for index, (body, plain) in enumerate(zip(with_plan.bodies, without.bodies, strict=True)):
        body_text = _dump(body).replace("logs-a", "logs-b")
        plain_text = _dump(plain)
        if body_text == plain_text:
            continue
        added_to.append(index)
        body = json.loads(body_text)
        # Nothing outside the conversation changed: not the system prompt, not the tools.
        assert _dump(_outside_messages(body)) == _dump(_outside_messages(plain))
        # Everything before the newest user message of the plain request is the same.
        newest = _newest_user_index(_messages(plain))
        assert _dump(_messages(body)[:newest]) == _dump(_messages(plain)[:newest])
        assert TURN_LINE not in _dump(body.get("system", ""))
    # The turn line went with the first request of the second and third turns; the reminder
    # with the request after the eighth read. Nothing else differed.
    assert added_to == [2, 3, 3 + REMINDER_ROUNDS]
    assert TURN_LINE in _dump(_newest(with_plan.bodies[2]))
    assert TURN_LINE in _dump(_newest(with_plan.bodies[3]))
    assert 'part=\\"unfinished\\"' in _dump(_newest(with_plan.bodies[3 + REMINDER_ROUNDS]))

    # The Greek plan came from the provider, reached the engine and went out again unchanged.
    assert [item.text for item in state.items] == list(STEPS)
    assert [item.text for item in state.constraints] == [REQUIREMENT]
    assert _sent_plan_arguments(with_plan.bodies[1], route) == PLAN_ARGS
    tool_names = {
        tool.get("name") or tool.get("function", {}).get("name")
        for tool in with_plan.bodies[0]["tools"]
    }
    assert PLAN_TOOL_NAME in tool_names
