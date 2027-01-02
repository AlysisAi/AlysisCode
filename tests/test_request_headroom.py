"""Fit the reply to the full provider prompt, without another model or counting request."""

import json
from types import SimpleNamespace

import httpx
import pytest

from alysis_code import token_budget
from alysis_code.config import AppConfig
from alysis_code.llm.factory import make_llm_client
from alysis_code.llm.gemini_interactions import GEMINI_INTERACTIONS_EXPERIMENT_ENV
from alysis_code.llm.metadata import (
    PROVIDER_METADATA_KEY,
    attach_provider_metadata_to_assistant_message,
)
from alysis_code.llm.output_limit import bind_request_context, measured_request_input
from alysis_code.llm.types import LLMError
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile
from alysis_code.request_estimation import estimate_provider_payload_tokens

PROTOCOLS = [
    "openai_compat",
    "openai_responses",
    "anthropic_messages",
    "gemini_generate_content",
    "gemini_interactions",
]


class Sent(BaseException):
    pass


def _client(monkeypatch, protocol, *, context=8192, model="fixture", thinking=None):
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: None)
    monkeypatch.setenv(GEMINI_INTERACTIONS_EXPERIMENT_ENV, "1")
    monkeypatch.setenv("ALYSIS_CONTEXT_WINDOW", str(context))
    monkeypatch.setenv("ALYSIS_MAX_OUTPUT_TOKENS", "6200")
    requests = []

    def capture(request):
        requests.append(json.loads(request.content))
        raise Sent

    cfg = _config(protocol, model)
    client = make_llm_client(
        cfg=cfg,
        api_key="fixture",
        model=model,
        enable_thinking=thinking,
        transport=httpx.MockTransport(capture),
    )
    return client, requests


def _config(protocol, model):
    profile = ProfileSpec(
        name="fixture",
        protocol=protocol,
        base_url="https://provider.invalid/v1",
        default_model=model,
    )
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    return cfg


def _output(body):
    settings = body.get("generationConfig", body.get("generation_config", body))
    return next(
        settings[k]
        for k in ("max_tokens", "max_completion_tokens", "max_output_tokens", "maxOutputTokens")
        if k in settings
    )


def _send(client, text, **kwargs):
    with pytest.raises(Sent):
        client.chat(messages=[{"role": "user", "content": text}], **kwargs)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_default_and_explicit_replies_fit_only_this_request(monkeypatch, protocol):
    client, sent = _client(monkeypatch, protocol)
    large = "Δοκιμή " * 800
    _send(client, large)
    _send(client, large, max_tokens=6800)
    _send(client, large, max_tokens=300)
    _send(client, "短い")
    assert len(sent) == 4
    prompt = {k: v for k, v in sent[0].items() if k in {"messages", "input", "contents"}}
    remaining = 8192 - estimate_provider_payload_tokens(prompt)
    assert 300 < remaining < 6200
    assert [_output(body) for body in sent] == [remaining, remaining, 300, 6200]


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_a_request_the_provider_counts_lower_keeps_its_whole_reply(monkeypatch, protocol):
    client, sent = _client(monkeypatch, protocol)
    large, over = "Δοκιμή " * 800, "Δοκιμή " * 4000
    for text in (large, over):
        with measured_request_input(client, lambda: 1900):
            _send(client, text)
    assert [_output(body) for body in sent] == [6200, 6200]
    # A size that is not known, or above our own, leaves it at our own.
    _send(client, large)
    for size in (None, 8000):
        with measured_request_input(client, lambda size=size: size):
            _send(client, large)
    assert _output(sent[2]) == _output(sent[3]) == _output(sent[4]) < 6200
    # The count of another chat, by another model, says nothing here. Nor does one that is over.
    client.model = "other"
    with measured_request_input(client, lambda: 1900):
        client.model = "fixture"
        with pytest.raises(LLMError):
            client.chat(messages=[{"role": "user", "content": over}])
    with measured_request_input(client, lambda: 8192), pytest.raises(LLMError) as error:
        client.chat(messages=[{"role": "user", "content": over}])
    assert error.value.provider_response_code == "context_length_exceeded"
    assert len(sent) == 5


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_exhausted_context_does_not_send_an_invalid_request(monkeypatch, protocol):
    client, sent = _client(monkeypatch, protocol)
    with pytest.raises(LLMError) as error:
        client.chat(messages=[{"role": "user", "content": "内容 " * 5000}], max_tokens=64)
    assert error.value.provider_response_code == "context_length_exceeded"
    assert not sent


@pytest.mark.parametrize("protocol", PROTOCOLS[:-1])
def test_tool_schemas_and_system_are_part_of_the_prompt(monkeypatch, protocol):
    client, sent = _client(monkeypatch, protocol)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "説明 " * 700,
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    with pytest.raises(Sent):
        client.chat(
            messages=[
                {"role": "system", "content": "Hinweis " * 800},
                {"role": "user", "content": "?"},
            ],
            tools=tools,
            stream=True,
        )
    assert 0 < _output(sent[0]) < 6200


def test_anthropic_manual_thinking_stays_inside_fitted_reply(monkeypatch):
    client, sent = _client(
        monkeypatch, "anthropic_messages", model="claude-haiku-4-5-20251001", thinking=True
    )
    _send(client, "人 " * 5500)
    assert 1024 <= sent[0]["thinking"]["budget_tokens"] < _output(sent[0]) < 3000
    with pytest.raises(LLMError) as error:
        client.chat(messages=[{"role": "user", "content": "人 " * 7400}])
    assert error.value.provider_response_code == "context_length_exceeded"
    assert len(sent) == 1


def test_responses_continuation_and_retry_use_the_full_history(monkeypatch):
    client, sent = _client(monkeypatch, "openai_responses")

    def reply(request):
        body = json.loads(request.content)
        sent.append(body)
        if len(sent) == 2:
            return httpx.Response(
                400, json={"error": {"message": "previous_response_id not found"}}
            )
        item = {
            "type": "message",
            "id": "m",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "OK"}],
        }
        return httpx.Response(200, json={"id": "resp_first", "output": [item]})

    client._transport = httpx.MockTransport(reply)
    first = {"role": "user", "content": "回答 " * 900}
    result = client.chat(messages=[first])
    assistant = attach_provider_metadata_to_assistant_message(
        {"role": "assistant", "content": result.content}, result
    )
    client.chat(messages=[first, assistant, {"role": "user", "content": "继续 " * 600}])
    assert len(sent) == 3 and sent[1]["previous_response_id"] == "resp_first"
    assert "previous_response_id" not in sent[2]
    assert _output(sent[1]) == _output(sent[2]) < _output(sent[0])


def test_responses_room_below_wire_minimum_does_not_round_up(monkeypatch):
    client, sent = _client(monkeypatch, "openai_responses")
    monkeypatch.setattr(
        "alysis_code.llm.openai_responses.estimate_provider_payload_tokens", lambda _: 8192 - 15
    )
    with pytest.raises(LLMError) as error:
        client.chat(messages=[{"role": "user", "content": "ok"}], max_tokens=16)
    assert error.value.provider_response_code == "context_length_exceeded"
    assert not sent


@pytest.mark.parametrize("protocol", ["anthropic_messages", "gemini_generate_content"])
def test_inline_image_bytes_are_not_text_tokens(monkeypatch, protocol):
    client, sent = _client(monkeypatch, protocol)
    encoded = "QUJD" * 10_000
    image = (
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}}
        if protocol == "anthropic_messages"
        else {"inlineData": {"mimeType": "image/png", "data": encoded}}
    )
    with pytest.raises(Sent):
        client.chat(messages=[{"role": "user", "content": [image]}], max_tokens=128)
    assert _output(sent[0]) == 128
    assert encoded in json.dumps(sent[0])


@pytest.mark.parametrize("model", ["gemini-4-neon", "gpt-6-luna", "claude-sonnet-5-5"])
def test_hosted_grant_and_context_override_are_independent(monkeypatch, model):
    from alysis_code.plan_limits import bind_plan_limits
    from tests.test_owl_plan_limits import Captured, config, mock_engine

    monkeypatch.setattr(token_budget, "_token_encoder", lambda: None)
    monkeypatch.setenv("ALYSIS_CONTEXT_WINDOW", "8192")
    monkeypatch.setenv("ALYSIS_MAX_OUTPUT_TOKENS", "7100")
    engine, sent = mock_engine(config(model))
    bind_plan_limits(engine, {model: 4000}, 6200, {model: 6100})
    for text in ("Hi", "Δοκιμή " * 800):
        with pytest.raises(Captured):
            engine.client.chat(messages=[{"role": "user", "content": text}], max_tokens=7100)
    assert len(sent) == 2
    assert _output(sent[0][1]) == 6100
    assert 5500 < _output(sent[1][1]) < 5800


def test_ignore_pricing_caps_unknown_windows_and_stale_bindings(monkeypatch):
    client, sent = _client(monkeypatch, "openai_compat")
    values = SimpleNamespace(context_window_tokens=8192, max_input_tokens=3000, source="user:x")
    bind_request_context(client, values)
    large = "Α " * 4000
    _send(client, large)
    client.model = "other"
    _send(client, large, max_tokens=6200)
    client.model = "fixture"
    values.source = "fallback"
    bind_request_context(client, values)
    _send(client, large, max_tokens=6200)
    assert 4000 < _output(sent[0]) < 4200
    assert _output(sent[1]) == _output(sent[2]) == 6200


def test_cli_reused_client_tracks_overrides_and_rolls_back_on_failure(monkeypatch):
    from alysis_code.cli_impl.chat import loop

    client, sent = _client(monkeypatch, "openai_compat")
    cfg = _config("openai_compat", "fixture")
    session = SimpleNamespace(
        cfg=cfg, client=client, router_client=None, conversation_compactor=None, mode="review"
    )
    monkeypatch.setattr(
        "alysis_code.config.resolve_api_key",
        lambda _: SimpleNamespace(key="fixture", source="fixture"),
    )
    monkeypatch.setattr(loop, "_rebuild_session_tools_for_mode", lambda **_: None, raising=False)
    monkeypatch.setattr(
        loop, "refresh_session_environment_context_message", lambda _: None, raising=False
    )
    monkeypatch.setattr(loop, "_refresh_chat_hud_context_cache", lambda _: None, raising=False)
    monkeypatch.setenv("ALYSIS_CONTEXT_WINDOW", "6400")
    loop._apply_config_menu_changes_to_session(session=session, cfg=cfg)
    assert session.client is client
    _send(client, "α " * 2000)

    def fail(**_):
        raise ValueError("aborted reload")

    monkeypatch.setattr(loop, "_rebuild_session_tools_for_mode", fail)
    monkeypatch.setenv("ALYSIS_CONTEXT_WINDOW", "12000")
    monkeypatch.setenv("ALYSIS_MAX_OUTPUT_TOKENS", "10000")
    with pytest.raises(ValueError, match="aborted reload"):
        loop._apply_config_menu_changes_to_session(session=session, cfg=cfg)
    _send(client, "α " * 2000)
    _send(client, "Hi")
    assert 4300 < _output(sent[0]) == _output(sent[1]) < 4400
    assert _output(sent[2]) == 6200


_SEAL = "gAAAA" + "Zm9vYmFy" * 5000


@pytest.mark.parametrize(
    ("protocol", "body"),
    [
        (
            "openai_responses",
            {
                "id": "resp_1",
                "output": [
                    {
                        "type": "reasoning",
                        "id": "rs_1",
                        "summary": [],
                        "encrypted_content": _SEAL,
                    },
                    {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_1",
                        "name": "λίστα",
                        "arguments": "{}",
                    },
                ],
            },
        ),
        (
            "anthropic_messages",
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "", "signature": _SEAL},
                    {"type": "tool_use", "id": "call_1", "name": "λίστα", "input": {}},
                ],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 9, "output_tokens": 9},
            },
        ),
    ],
)
def test_sealed_thinking_does_not_fill_the_window(monkeypatch, protocol, body):
    client, sent = _client(monkeypatch, protocol, context=12_000)

    def reply(request):
        sent.append(json.loads(request.content))
        if len(sent) == 2:
            raise Sent
        return httpx.Response(200, json=body)

    client._transport = httpx.MockTransport(reply)
    first = {"role": "user", "content": "Φτιάξε τη λίστα"}
    result = client.chat(messages=[first])
    assistant = attach_provider_metadata_to_assistant_message(
        {
            "role": "assistant",
            "content": result.content,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "λίστα", "arguments": "{}"},
                }
            ],
        },
        result,
    )
    # The history as after a restart: nothing of it is left on the server.
    for metadata in assistant[PROVIDER_METADATA_KEY].values():
        if isinstance(metadata, dict):
            metadata.pop("response_id", None)
    with pytest.raises(Sent):
        client.chat(
            messages=[
                first,
                assistant,
                {"role": "tool", "tool_call_id": "call_1", "content": "ναι"},
            ]
        )
    assert _SEAL in json.dumps(sent[1])
    # It takes some room, but not the 10,000 tokens and more that its letters would.
    assert _output(sent[1]) == 6200


@pytest.mark.parametrize(
    "block",
    [
        {"type": "reasoning", "encrypted_content": _SEAL},
        {"type": "reasoning.encrypted", "data": _SEAL},
        {"type": "thinking", "thinking": "σκέψη", "signature": _SEAL},
        {"type": "redacted_thinking", "data": _SEAL},
        {"functionCall": {"name": "f", "args": {}}, "thoughtSignature": _SEAL},
        {"extra_content": {"google": {"thought_signature": _SEAL}}},
    ],
)
def test_sealed_thinking_weighs_less_than_its_letters(block):
    short = json.loads(json.dumps(block).replace(_SEAL, ""))
    added = estimate_provider_payload_tokens({"input": [block]}) - estimate_provider_payload_tokens(
        {"input": [short]}
    )
    assert 0 < added < len(_SEAL) / 10


def test_the_same_letters_elsewhere_are_text():
    call = {"type": "tool_use", "name": "f", "input": {"signature": _SEAL, "data": _SEAL}}
    assert estimate_provider_payload_tokens({"messages": [call]}) > len(_SEAL) / 4
