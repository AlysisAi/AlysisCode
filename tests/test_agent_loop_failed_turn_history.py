from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from alysis_code.agent_loop import ToolDef, _resolve_session_pinned_prefix_len, create_session
from alysis_code.cli_impl.commands.chat_resume_helpers import _load_chat_resume_messages
from alysis_code.compaction.spans import UNFINISHED_REPLY_CUT_OFF, UNFINISHED_REPLY_KEY
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.openai_compat import LLMError, LLMResponse, OpenAICompatClient, ToolCall
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.session_store import read_session_events
from alysis_code.surface.noop_surface import NoopSurface


class _Client:
    model = "test-model"
    temperature = 0.2

    def __init__(self, responses: list[Any], *, partial_text: str = "") -> None:
        self.responses = iter(responses)
        self.partial_text = partial_text
        self.requests: list[list[dict[str, Any]]] = []

    def chat(self, *, messages: list[dict[str, Any]], on_text_delta=None, **kwargs: Any):
        self.requests.append(copy.deepcopy(messages))
        response = next(self.responses)
        if isinstance(response, BaseException):
            if self.partial_text and on_text_delta is not None:
                on_text_delta(self.partial_text)
            raise response
        return response


class _Surface(NoopSurface):
    def __init__(self) -> None:
        self.deltas: list[str] = []

    def on_assistant_token(self, text: str) -> None:
        self.deltas.append(text)

    def emit_message_delta(self, text: str, **kwargs: Any) -> None:
        self.deltas.append(text)


def _session(tmp_path: Path, client: Any) -> Any:
    cfg = AppConfig(model="test-model", routing_mode="code_only", stream=True)
    cfg.extra_fields = {
        "model_metadata_overrides": {
            "models": {"test-model": {"context_window_tokens": 32768, "max_output_tokens": 2048}},
        }
    }
    return create_session(
        cfg=cfg,
        root=tmp_path,
        mode="review",
        yes=True,
        max_steps=4,
        no_log=False,
        client_override=client,
        compactor_client_override=client,
        hooks_enabled=False,
        surface=_Surface(),
        session_log_dir_override=tmp_path / "sessions",
        enable_compaction=False,
        enable_conversation_summarization=False,
        enable_tool_output_offload=False,
    )


def _reply(text: str = "Understood.") -> LLMResponse:
    return LLMResponse(content=text, tool_calls=[], raw={})


def _user_contents(messages: list[dict[str, Any]]) -> list[Any]:
    return [message.get("content") for message in messages if message.get("role") == "user"]


@pytest.mark.parametrize("chat_only", [False, True])
@pytest.mark.parametrize("partial_text", ["", "Let me check that. "])
@pytest.mark.parametrize(
    "constraint,followup",
    [
        ("Leo can't do anything before 10:30 am.", "Maya needs to leave at 11:45. What works?"),
        ("Please keep the existing public API unchanged.", "What approach would you suggest?"),
    ],
)
def test_failed_answer_preserves_input_for_followup_and_resume(
    tmp_path: Path, chat_only: bool, partial_text: str, constraint: str, followup: str
) -> None:
    client = _Client([LLMError("connection timed out"), _reply()], partial_text=partial_text)
    session = _session(tmp_path, client)
    prefix_len = _resolve_session_pinned_prefix_len(session)
    try:
        with pytest.raises(LLMError, match="connection timed out"):
            session.run_turn(constraint, chat_only=chat_only)
        assert _resolve_session_pinned_prefix_len(session) == prefix_len
        # A turn keeps what the person saw of its answer; a bare question to the model doesn't.
        kept = partial_text if not chat_only else ""
        unfinished = {
            "role": "assistant",
            "content": kept,
            UNFINISHED_REPLY_KEY: UNFINISHED_REPLY_CUT_OFF,
        }
        assert session.messages[prefix_len:] == [
            {"role": "user", "content": constraint},
            *([unfinished] if kept else []),
        ]
        if partial_text:
            assert partial_text in session.surface.deltas
        assert _load_chat_resume_messages(session.store.path) == session.messages[prefix_len:]

        assert session.run_turn(followup, chat_only=chat_only) == 0
        assert len(client.requests) == 2
        asked, asked_next = _user_contents(client.requests[-1])[-2:]
        assert asked == constraint
        if kept:
            assert "unfinished" in asked_next and asked_next.endswith(f"\n\n{followup}")
        else:
            assert asked_next == followup
        assert _user_contents(client.requests[-1]).count(constraint) == 1
        assert _load_chat_resume_messages(session.store.path) == session.messages[prefix_len:]
        assert [
            message
            for message in client.requests[-1]
            if message.get("role") == "assistant" and message.get("content") == partial_text
        ] == ([{"role": "assistant", "content": kept}] if kept else [])
        events = list(read_session_events(session.store.path))
        assert any(event.get("type") == "terminal_error" for event in events)
    finally:
        session.close()


def test_repeated_failed_submissions_remain_distinct_after_resume(tmp_path: Path) -> None:
    prompt = "Keep the report anonymous, please."
    followup = "Could you try again now?"
    client = _Client([LLMError("offline"), LLMError("offline"), _reply()])
    session = _session(tmp_path, client)
    try:
        for _ in range(2):
            with pytest.raises(LLMError, match="offline"):
                session.run_turn(prompt)
        assert _user_contents(_load_chat_resume_messages(session.store.path)) == [prompt, prompt]
        assert session.run_turn(followup) == 0
        assert _user_contents(client.requests[-1])[-3:] == [prompt, prompt, followup]
        assert _user_contents(_load_chat_resume_messages(session.store.path)) == [
            prompt,
            prompt,
            followup,
        ]
    finally:
        session.close()


def test_error_after_completed_tool_preserves_results_without_reexecuting(tmp_path: Path) -> None:
    client = _Client(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="probe-1", name="noop_probe", arguments={})],
                raw={},
            ),
            LLMError("connection timed out"),
            _reply(),
        ]
    )
    session = _session(tmp_path, client)
    executions: list[dict[str, Any]] = []

    def run(args: dict[str, Any]) -> dict[str, Any]:
        executions.append(args)
        return {"ok": True, "value": "recorded result"}

    session.tools["noop_probe"] = ToolDef(
        name="noop_probe",
        description="Read a diagnostic value.",
        parameters={"type": "object", "properties": {}},
        run=run,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    try:
        with pytest.raises(LLMError, match="connection timed out"):
            session.run_turn("Read the diagnostic value, please.")
        assert len(executions) == 1
        assert session.run_turn("What did you find?") == 0
        assert len(executions) == 1
        tools = [m for m in client.requests[-1] if m.get("role") == "tool"]
        assert len(tools) == 1 and tools[0]["tool_call_id"] == "probe-1"
        assert "recorded result" in tools[0]["content"]
        replay = _load_chat_resume_messages(session.store.path)
        assert [m for m in replay if m.get("role") == "tool"] == tools
    finally:
        session.close()


def test_cancelled_answer_keeps_accepted_input(tmp_path: Path) -> None:
    prompt = "Please use the figures I gave you, without estimating missing values."
    client = _Client([KeyboardInterrupt(), _reply()])
    session = _session(tmp_path, client)
    try:
        with pytest.raises(KeyboardInterrupt):
            session.run_turn(prompt)
        assert session.run_turn("Let's continue.") == 0
        assert _user_contents(client.requests[-1]).count(prompt) == 1
        assert _user_contents(_load_chat_resume_messages(session.store.path)).count(prompt) == 1
    finally:
        session.close()


SEEN = "Ο φαροφύλακας λεγόταν Μάρκος. "


def _anthropic(*ending: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    usage = {"input_tokens": 1, "output_tokens": 0}
    message = {"id": "m", "type": "message", "role": "assistant", "content": [], "usage": usage}
    return AnthropicMessagesClient, [
        {"type": "message_start", "message": message},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": SEEN},
        },
        *ending,
    ]


def _responses(*ending: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    delta = {"type": "response.output_text.delta", "output_index": 0, "content_index": 0}
    return OpenAIResponsesClient, [{**delta, "delta": SEEN}, *ending]


def _completions(*ending: dict[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
    return OpenAICompatClient, [{"choices": [{"index": 0, "delta": {"content": SEEN}}]}, *ending]


_REFUSED = [
    {"type": "content_block_stop", "index": 0},
    {
        "type": "message_delta",
        "delta": {"stop_reason": "refusal"},
        "usage": {"output_tokens": 9},
    },
    {"type": "message_stop"},
]
_FILTERED = {
    "type": "response.incomplete",
    "response": {
        "status": "incomplete",
        "incomplete_details": {"reason": "content_filter"},
        "output": [],
    },
}
_HALF_CALL = {
    "choices": [
        {
            "index": 0,
            "delta": {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "half-call",
                        "function": {"name": "fs_write", "arguments": '{"path": "μισ'},
                    }
                ]
            },
        }
    ]
}


def _error(code: str) -> dict[str, Any]:
    return {"error": {"code": code, "type": code, "message": "The reply ended here."}}


@pytest.mark.parametrize(
    ("wire", "kept"),
    [
        pytest.param(_anthropic(*_REFUSED), False, id="messages-refused"),
        pytest.param(_responses(_FILTERED), False, id="responses-filtered"),
        pytest.param(
            _responses({"type": "error", **_error("content_policy_violation")}),
            False,
            id="responses-policy",
        ),
        pytest.param(_completions(_error("content_filter")), False, id="completions-filtered"),
        pytest.param(_completions(_error("invalid_value")), True, id="completions-broke-off"),
        pytest.param(
            _completions(_HALF_CALL, _error("invalid_value")), True, id="completions-half-call"
        ),
    ],
)
def test_only_text_the_provider_did_not_withhold_is_sent_again(
    tmp_path: Path, wire: tuple[Any, list[dict[str, Any]]], kept: bool
) -> None:
    client_type, events = wire
    body = "".join(
        f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n" for event in events
    )

    def answer(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    client = client_type(
        base_url="https://provider.invalid/v1",
        api_key="k",
        model="test-model",
        transport=httpx.MockTransport(answer),
    )
    session = _session(tmp_path, client)
    try:
        with pytest.raises(LLMError):
            session.run_turn("Γράψε μια ιστορία")
        assert SEEN in "".join(session.surface.deltas)
        follow_up = _Client([_reply()])
        session.client = follow_up
        assert session.run_turn("Πώς τον έλεγαν;") == 0
        replayed = _load_chat_resume_messages(session.store.path)
    finally:
        session.close()

    request = json.dumps(follow_up.requests[-1], ensure_ascii=False)
    assert (SEEN in request) is kept and ("reply is unfinished" in request) is kept
    assert (SEEN in json.dumps(replayed, ensure_ascii=False)) is kept
    assert "half-call" not in request and "μισ" not in request


def test_a_printed_tool_call_that_was_cut_off_is_not_sent_again(tmp_path: Path) -> None:
    printed = SEEN + '\n<tool_call>\n{"name": "fs_write", "arguments": {"path": "μισ'
    client = _Client([LLMError("connection timed out"), _reply()], partial_text=printed)
    session = _session(tmp_path, client)
    try:
        with pytest.raises(LLMError):
            session.run_turn("Γράψε μια ιστορία")
        assert session.run_turn("Πώς τον έλεγαν;") == 0
    finally:
        session.close()

    request = json.dumps(client.requests[-1], ensure_ascii=False)
    assert SEEN.strip() in request
    assert "μισ" not in request and "<tool_call>" not in request
