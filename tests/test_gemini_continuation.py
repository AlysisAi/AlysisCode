"""Native Gemini REST and hosted SSE use a single bounded, non-replayable decode."""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from alysis_code import model_registry
from alysis_code.cancellation import CooperativeCancellationError, EventCancellationToken
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.metadata import attach_provider_metadata_to_assistant_message
from alysis_code.llm.output_limit import bind_request_context
from alysis_code.llm.types import LLMError, LLMOutputLimitError
from alysis_code.llm_error_display import friendly_llm_error_message

MESSAGES = [{"role": "system", "content": "Consigne"}, {"role": "user", "content": "進めて"}]
MODEL = "gemini-4-neon"
TOKEN = "fixture-opaque-01"


def _chunk(reason, parts, *, token=None, prompt=30, output=1, thinking=0, cached=0):
    candidate = {"content": {"role": "model", "parts": parts}}
    if reason:
        candidate["finishReason"] = reason
    if token is not None:
        candidate["continuationToken"] = token
    return {
        "candidates": [candidate],
        "usageMetadata": {
            "promptTokenCount": prompt,
            "candidatesTokenCount": output,
            "thoughtsTokenCount": thinking,
            "totalTokenCount": prompt + output + thinking,
            "cachedContentTokenCount": cached,
        },
    }


def _sse(*chunks):
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        text=": keepalive\n\n" + "".join(f"data: {json.dumps(c)}\n\n" for c in chunks),
    )


def _client(handler, *, hosted=False, **kwargs):
    return GeminiGenerateContentClient(
        base_url="https://gateway.invalid/v1" if hosted else "https://provider.invalid/v1beta",
        provider_key="alysis" if hosted else "gemini",
        model=MODEL,
        api_key="fixture",
        transport=httpx.MockTransport(handler),
        provider_sleep_fn=lambda _: None,
        **kwargs,
    )


@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("stream", [True, False])
def test_native_long_decode_uses_only_latest_token_and_bills_each_hop(hosted, stream, caplog):
    calls = []
    events = []
    signature = "signed-function"
    parts = [
        {"text": "τέλος"},
        {"functionCall": {"name": "lookup", "args": {"q": "東京"}}, "thoughtSignature": signature},
    ]

    def send(request):
        body = json.loads(request.content)
        if hosted:
            assert request.url.path == "/v1/generateContent"
            assert request.headers["authorization"] == "Bearer fixture"
            assert "x-goog-api-key" not in request.headers
            assert body == {"model": MODEL, "stream": True, "request": body["request"]}
            body = body["request"]
        else:
            method = "streamGenerateContent" if stream else "generateContent"
            assert request.url.path == f"/v1beta/models/{MODEL}:{method}"
            assert request.headers["x-goog-api-key"] == "fixture"
            assert "authorization" not in request.headers
        calls.append(body)
        if len(calls) == 1:
            chunk = _chunk("CONTINUATION", [], token=TOKEN, thinking=7, output=0, cached=1)
        elif len(calls) == 2:
            chunk = _chunk(
                "CONTINUATION", [{"text": "始"}], token=TOKEN + "2", prompt=37, output=3, cached=5
            )
        else:
            chunk = _chunk("STOP", parts, prompt=40, output=8, thinking=2, cached=6)
        return _sse(chunk) if hosted or stream else httpx.Response(200, json=chunk)

    client = _client(send, hosted=hosted)
    client.set_declared_output_limit(200_000)
    if hosted:
        client._plan_output_limit = (MODEL, 140_000)
    response = client.chat(
        messages=MESSAGES,
        tools=[
            {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}
        ],
        stream=stream,
        on_text_delta=events.append,
    )
    initial = calls[0]
    assert initial["generationConfig"]["maxOutputTokens"] == (140_000 if hosted else 200_000)
    assert initial["tools"] and initial["systemInstruction"] and "continuationToken" not in initial
    assert calls == [
        initial,
        dict(initial, continuationToken=TOKEN),
        dict(initial, continuationToken=TOKEN + "2"),
    ]
    assert events == (["始", "τέλος"] if stream else [])
    assert response.content == "始τέλος"
    assert len(response.tool_calls) == 1 and response.tool_calls[0].arguments == {"q": "東京"}
    assert response.raw["candidates"][0]["content"]["parts"][-1] == parts[-1]
    assert signature in repr(response.provider_metadata)
    assert TOKEN not in repr(response) + caplog.text
    usage = response.usage
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (107, 20, 127)
    assert usage.reasoning_tokens == 9 and usage.cached_prompt_tokens == 12
    assert usage.raw_provider_usage["initialPromptTokenCount"] == 30
    assert usage.input_tokens_scope == "interaction"
    assistant = attach_provider_metadata_to_assistant_message(
        {
            "role": "assistant",
            "content": response.content,
            "tool_calls": [
                {
                    "id": response.tool_calls[0].id,
                    "type": "function",
                    "function": {"name": "lookup", "arguments": json.dumps({"q": "東京"})},
                }
            ],
        },
        response,
    )
    client.chat(
        messages=[
            *MESSAGES,
            assistant,
            {"role": "tool", "tool_call_id": response.tool_calls[0].id, "content": "ok"},
        ],
        stream=stream,
    )
    assert calls[-1]["contents"][-2]["parts"][-1] == parts[-1]
    assert "id" not in calls[-1]["contents"][-1]["parts"][0]["functionResponse"]
    assert TOKEN not in repr(calls[-1])


@pytest.fixture
def agent(tmp_path):
    from alysis_code.agent_loop import create_session
    from alysis_code.config import AppConfig

    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=tmp_path,
        mode="review",
        yes=True,
        max_steps=6,
        no_log=False,
        api_key_override="fixture",
        session_log_dir_override=tmp_path / "sessions",
        verification_enabled=False,
    )
    try:
        yield session
    finally:
        session.close()


def test_real_turn_projects_over_temporary_tools_and_trimmed_final_text(agent):
    replies = iter(
        [
            _chunk("CONTINUATION", [], token=TOKEN, prompt=151, thinking=128, output=0),
            _chunk("STOP", [{"text": "終了\n"}], prompt=279, thinking=135, output=249),
        ]
    )
    agent.client = _client(lambda _: _sse(next(replies)), hosted=True)
    assert agent.run_turn("What is 4 plus 7?") == 0
    assert agent.messages[-1]["content"] == "終了"
    assert agent.context_left().used_input_tokens == 663
    assert agent.usage_summary.totals()["total_tokens"] == 942
    agent.tool_list = [{"type": "function", "function": {"name": "changed"}}]
    assert agent.context_left().token_count_source == "local_estimate"


@pytest.mark.parametrize("hosted,finish", [(True, "STOP"), (False, "MAX_TOKENS")])
def test_continued_context_tracks_initial_prompt_and_generation_once(agent, hosted, finish):
    from alysis_code.cli_impl.commands.startup import _chat_context_percent_value
    from alysis_code.llm.metadata import assistant_message_from_response
    from alysis_code.provider_usage import restore_provider_usage, session_provider_usage
    from alysis_code.session_store import read_session_events

    calls = []

    def send(request):
        body = json.loads(request.content)
        calls.append(body["request"] if hosted else body)
        if len(calls) == 1:
            frame = _chunk("CONTINUATION", [], token=TOKEN, prompt=151, thinking=128, output=0)
        else:
            frame = _chunk(finish, [{"text": "終了"}], prompt=279, thinking=135, output=249)
        return _sse(frame) if hosted else httpx.Response(200, json=frame)

    client = _client(send, hosted=hosted)
    if finish == "MAX_TOKENS":
        with pytest.raises(LLMOutputLimitError) as error:
            client.chat(messages=MESSAGES, max_tokens=512, stream=False)
        response = error.value.response
    else:
        response = client.chat(messages=MESSAGES, max_tokens=512, stream=False)
    assert calls == [calls[0], dict(calls[0], continuationToken=TOKEN)]
    assert calls[0]["generationConfig"]["maxOutputTokens"] == 512
    session = agent
    session.client = client
    session.messages = list(MESSAGES)
    session.tool_list = []
    record = session._record_llm_usage(
        client=client,
        response=response,
        messages=list(MESSAGES),
        tool_list=[],
        operation="main_llm",
    )
    assert (record.prompt_tokens, record.completion_tokens, record.total_tokens) == (430, 512, 942)
    assert record.input_tokens_scope == "interaction" and record.prompt_estimate_error_ratio is None
    assert session.context_left().used_input_tokens == 663
    session.messages.append(assistant_message_from_response(response))
    assert session.context_left().used_input_tokens == 663
    restored = SimpleNamespace(
        client=client, _hud_context_cache=SimpleNamespace(context_window_tokens=1000)
    )
    restore_provider_usage(restored, session.store.path)
    assert session_provider_usage(restored)["input_tokens"] == 430
    assert _chat_context_percent_value(restored) == pytest.approx(33.7)
    for invalid in (None, True, -1, 431):
        restored.last_provider_usage["initial_prompt_tokens"] = invalid
        assert _chat_context_percent_value(restored) is None

    def compact_check():
        session.refresh_compactor_calibration_filters()
        session.conversation_compactor.maybe_compact(
            messages=session.messages,
            tool_list=[],
            main_model=client.model,
        )
        return [
            e["payload"]
            for e in read_session_events(session.store.path)
            if e["type"] == "compaction_check"
        ][-1]

    check = compact_check()
    assert check["comparison_tokens"] == 663 and check["token_count_source"] == "mixed"
    session.messages.append({"role": "user", "content": "continue"})
    projected = session.context_left().used_input_tokens
    assert projected > 663 and compact_check()["comparison_tokens"] == projected
    session.messages[1] = {"role": "user", "content": "edited"}
    assert (
        session.context_left().used_input_tokens < 663
        and compact_check()["comparison_tokens"] < 663
    )
    session.messages[1] = MESSAGES[1]
    client.model = "other"
    assert (
        session.context_left().used_input_tokens < 663
        and compact_check()["comparison_tokens"] < 663
    )
    assert len(calls) == 2


def test_hosted_full_window_allows_short_provider_slices():
    remaining = limit = 1_048_576 - 151
    prompts = []

    def send(request):
        nonlocal remaining
        body = json.loads(request.content)["request"]
        assert body["generationConfig"]["maxOutputTokens"] == limit
        prompts.append(151 + limit - remaining)
        count = min(10_240, remaining)
        remaining -= count
        if remaining:
            return _sse(
                _chunk(
                    "CONTINUATION",
                    [],
                    token=f"opaque-{len(prompts)}",
                    prompt=prompts[-1],
                    thinking=count,
                    output=0,
                )
            )
        return _sse(_chunk("STOP", [{"text": "OK"}], prompt=prompts[-1], thinking=count - 1))

    client = _client(send, hosted=True)
    client.set_declared_output_limit(limit)
    response = client.chat(messages=MESSAGES, max_tokens=limit)
    assert remaining == 0 and len(prompts) == 103
    assert response.usage.completion_tokens == limit
    assert response.usage.total_tokens == sum(prompts) + limit


def test_stream_checkpoints_are_not_hops_or_extra_usage():
    calls = []

    def send(request):
        calls.append(request)
        return _sse(
            _chunk(None, [{"text": "一"}], token=TOKEN, output=5),
            _chunk(None, [{"text": "二"}], token=TOKEN + "2", output=9),
            _chunk("STOP", [{"text": "三"}], output=12),
        )

    result = _client(send, hosted=True).chat(messages=MESSAGES, max_tokens=50)
    assert len(calls) == 1 and result.content == "一二三"
    assert result.usage.completion_tokens == 12 and result.usage.prompt_tokens == 30
    assert TOKEN not in repr(result)


def test_max_tokens_never_resumes_or_executes_incomplete_tools():
    calls = []

    def send(request):
        calls.append(request)
        partial = [{"functionCall": {"name": "incomplete", "args": {}}}]
        return _sse(_chunk("MAX_TOKENS", partial, token=TOKEN, output=0, thinking=64))

    with pytest.raises(LLMOutputLimitError) as error:
        _client(send, hosted=True).chat(messages=MESSAGES, max_tokens=64)
    assert len(calls) == 1
    result = error.value.response
    assert not result.tool_calls and result.usage.completion_tokens == 64
    assert TOKEN not in repr(result)


def test_hosted_skips_google_count_and_explicit_cache():
    calls = []

    def send(request):
        calls.append(request.url.path)
        assert request.headers["accept"] == "text/event-stream"
        assert "unused" not in request.content.decode()
        return _sse(_chunk("STOP", [{"text": "OK"}]))

    client = _client(
        send,
        hosted=True,
        explicit_cached_content_enabled=True,
        cached_content_min_tokens=1,
        prompt_cache_key="unused",
    )
    assert client.count_input_tokens(messages=MESSAGES) is None
    client.chat(messages=MESSAGES, max_tokens=32)
    assert calls == ["/v1/generateContent"]


@pytest.mark.parametrize(
    "case", ["missing", "repeat", "no_progress", "overrun", "eof", "http", "cancel"]
)
def test_uncertain_or_invalid_generation_never_replays(case, caplog):
    calls = []
    event = threading.Event()
    cancel = EventCancellationToken(event)

    def send(request):
        calls.append(request)
        if len(calls) > 1 and case == "http":
            return httpx.Response(503, json={"error": {"message": TOKEN}})
        if case == "cancel":
            event.set()
        return _sse(
            _chunk(
                None if case == "eof" else "CONTINUATION",
                [{"text": "x"}],
                token=None if case == "missing" else TOKEN,
                output={"overrun": 80, "no_progress": 0}.get(case, 1),
            )
        )

    with pytest.raises(CooperativeCancellationError if case == "cancel" else LLMError) as error:
        _client(send, hosted=True).chat(messages=MESSAGES, max_tokens=64, cancellation_token=cancel)
    assert len(calls) == (2 if case in {"repeat", "http"} else 1)
    assert TOKEN not in str(error.value) + caplog.text


@pytest.mark.parametrize("hosted", [True, False])
def test_dropped_stream_after_checkpoint_does_not_restart(hosted, caplog):
    class Dropped(httpx.SyncByteStream):
        def __iter__(self):
            yield _sse(_chunk(None, [{"text": "first"}], token=TOKEN)).content
            raise httpx.ReadError(TOKEN)

    calls = []

    def send(request):
        calls.append(request)
        return httpx.Response(200, stream=Dropped())

    with pytest.raises(LLMError) as error:
        _client(send, hosted=hosted).chat(messages=MESSAGES, max_tokens=98_000, stream=True)
    assert len(calls) == 1
    assert TOKEN not in str(error.value) + caplog.text


def test_bounded_short_hops(monkeypatch):
    monkeypatch.setattr("alysis_code.llm.gemini_continuation.MAX_HOPS", 3)
    calls = []

    def send(request):
        calls.append(request)
        return _sse(_chunk("CONTINUATION", [], token=TOKEN + str(len(calls)), output=0, thinking=1))

    with pytest.raises(LLMError):
        _client(send, hosted=True).chat(messages=MESSAGES, max_tokens=4096)
    assert len(calls) == 3


def test_each_hop_preserves_fitted_and_requested_allowance(monkeypatch):
    monkeypatch.setattr(
        "alysis_code.llm.gemini_generate_content.estimate_provider_payload_tokens", lambda _: 900
    )
    calls = []

    def send(request):
        body = json.loads(request.content)["request"]
        calls.append(body["generationConfig"]["maxOutputTokens"])
        if "continuationToken" not in body:
            return _sse(_chunk("CONTINUATION", [], token=TOKEN, thinking=1, output=0))
        return _sse(_chunk("STOP", [{"text": "OK"}]))

    client = _client(send, hosted=True)
    client._plan_output_limit = (MODEL, 2048)
    bind_request_context(
        client, SimpleNamespace(source="user:override", context_window_tokens=1024)
    )
    client.chat(messages=MESSAGES, max_tokens=4096)
    client.chat(messages=MESSAGES, max_tokens=17)
    assert calls == [124, 124, 17, 17]


def test_sse_error_or_malformed_frame_keeps_token_out_of_diagnostics(caplog):
    calls = []

    def send(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse(_chunk("CONTINUATION", [], token=TOKEN, thinking=1, output=0))
        return httpx.Response(200, text=f"event: {TOKEN}\ndata: nonsense\n\n")

    with pytest.raises(LLMError) as error:
        _client(send, hosted=True).chat(messages=MESSAGES, max_tokens=2048)
    assert TOKEN not in str(error.value) + caplog.text
    assert len(calls) == 2


@pytest.mark.parametrize(
    "case", ["missing_usage", "invalid_count", "bad_cursor", "total_exceeded", "provider_error"]
)
def test_invalid_continuation_never_escapes_the_call(case, caplog):
    calls = []

    def send(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse(_chunk("CONTINUATION", [], token=TOKEN, thinking=10, output=0))
        if case == "provider_error":
            return _sse({"error": {"code": "plan_limit_reached", "message": TOKEN}})
        chunk = _chunk("CONTINUATION", [], token=TOKEN + "2", thinking=7, output=0)
        if case == "missing_usage":
            chunk.pop("usageMetadata")
        elif case == "invalid_count":
            chunk["usageMetadata"]["thoughtsTokenCount"] = True
        elif case == "bad_cursor":
            chunk["candidates"][0]["continuationToken"] = {"x": TOKEN}
        return _sse(chunk)

    with pytest.raises(LLMError) as error:
        _client(send, hosted=True).chat(
            messages=MESSAGES, max_tokens=16 if case == "total_exceeded" else 128
        )
    assert len(calls) == 2 and TOKEN not in str(error.value) + caplog.text
    if case == "provider_error":
        assert error.value.provider_response_code == "plan_limit_reached"


def test_direct_client_uses_catalog_allowance_without_a_factory_override():
    calls = []

    def send(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json=_chunk("STOP", [{"text": "OK"}]))

    response = _client(send).chat(messages=MESSAGES, stream=False)
    assert response.content == "OK"
    cap = model_registry.catalog_model_capabilities(MODEL, "gemini")
    assert 65_536 < calls[0]["generationConfig"]["maxOutputTokens"] < cap["context_window_tokens"]


def test_a_busy_refusal_inside_a_continuation_hop_is_named_and_never_replayed():
    from alysis_code.owls_failures import exception_facts

    calls = []

    def send(request):
        calls.append(request)
        if len(calls) == 1:
            return _sse(_chunk("CONTINUATION", [], token=TOKEN, thinking=10, output=0))
        return _sse({"error": {"code": "hosted_capacity_exceeded", "message": "Απασχολημένο."}})

    with pytest.raises(LLMError) as error:
        _client(send, hosted=True).chat(messages=MESSAGES, max_tokens=128)
    # Like a busy HTTP answer to the hop: the turn hears it was busy, and nothing is replayed.
    assert len(calls) == 2
    assert exception_facts(error.value, structured=True)["status"] == 429


@pytest.mark.parametrize("in_stream", [False, True])
def test_hosted_refusal_of_the_first_request_keeps_the_gateways_reason(in_stream):
    # No cursor was sent or received yet, so the gateway's words cannot hold one.
    code, words = (
        ("hosted_capacity_exceeded", "Hosted model capacity is busy. Retry in 20 seconds.")
        if in_stream
        else ("plan_limit_reached", "Weekly fair-use limit reached (300 credits in 7 days).")
    )
    refusal = {"error": {"code": code, "message": words}}

    def send(_request):
        return _sse(refusal) if in_stream else httpx.Response(429, json=refusal)

    with pytest.raises(LLMError) as error:
        _client(send, hosted=True).chat(messages=MESSAGES, stream=True)
    prefix, _, body = str(error.value).partition(": ")
    assert prefix == "LLM error 429"
    assert json.loads(body) == refusal
    assert friendly_llm_error_message(error.value) == words
