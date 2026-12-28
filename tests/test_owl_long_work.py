"""An owl that is still working is not cut off for being quiet."""

from __future__ import annotations

import json
import threading
import time
from contextlib import closing

import httpx
import pytest

from alysis_code.cancellation import CombinedCancellationToken, note_progress
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from tests.test_acp_agent import (  # noqa: F401
    _owl_events,
    _owl_prompt,
    _voice_session,
    host_for,
    owl_clock,
)
from tests.test_owl_stream_recovery import (  # noqa: F401
    _Engine,
    _Model,
    _open,
    _terminal,
    workspace,
)


@pytest.fixture
def bridge_clock(monkeypatch, owl_clock):  # noqa: F811
    class Clock:
        monotonic = staticmethod(lambda: owl_clock.now)

        def __getattr__(self, name):
            return getattr(time, name)

    monkeypatch.setattr("alysis_code.ide.stdio_bridge.time", Clock())
    return owl_clock


@pytest.mark.parametrize("goes_silent", [False, True])
def test_a_model_that_streams_privately_is_not_timed_out(
    workspace,  # noqa: F811
    monkeypatch,
    bridge_clock,
    goes_silent,
):
    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            token = kwargs["cancellation_token"]
            for _ in range(10):
                bridge_clock.now += 30
                note_progress(token)
                time.sleep(0.05)
                token.throw_if_cancelled("cancelled_by_user")
            if goes_silent:
                bridge_clock.now += 121
                assert token.wait(10)
                token.throw_if_cancelled("cancelled_by_user")
            return super().chat(messages=messages, **kwargs)

    with closing(_Engine(workspace, monkeypatch, Model("Το έγγραφο είναι έτοιμο."))) as host:
        sid, _ = _open(host)
        host.answer(host.request("session/prompt", _owl_prompt(sid, "t", "Γράψε το έγγραφο.")))
        terminal = _terminal(host, sid)
        if goes_silent:
            assert terminal["type"] == "turn.failed" and terminal["cause"] == "timeout"
        else:
            assert terminal["type"] == "turn.done"
            assert terminal["summary"] == "Το έγγραφο είναι έτοιμο."


def test_a_long_computer_step_is_not_timed_out(host_for, owl_clock):  # noqa: F811
    release, cut_off = threading.Event(), []

    def turn(session, message, token):
        session.surface.emit_tool_call_started("call", "mcp__computer__vm_exec", "{}")
        assert release.wait(10)
        cut_off.append(token.wait(1.5))
        session.surface.emit_tool_call_completed("call", True, "ok")
        session.surface.emit_message_end("Έτοιμο.")
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    job = host.request("session/prompt", _owl_prompt(sid, "t", "Τρέξε το."))
    host.out.wait_for(
        lambda m: (
            m.get("params", {}).get("update", {}).get("event", {}).get("type") == "step.started"
        )
    )
    owl_clock.now += 280
    release.set()
    host.out.wait_for(lambda m: m.get("id") == job)
    assert cut_off == [False]
    assert _owl_events(host, sid)[-1].get("cause") != "timeout"


class _Token:
    is_cancelled = False
    notes = 0

    def note_progress(self):
        self.notes += 1


def _sse(*events):
    body = "".join(
        (f"event: {e['type']}\n" if isinstance(e, dict) and "type" in e else "")
        + f"data: {json.dumps(e, ensure_ascii=False)}\n\n"
        for e in events
    )
    return httpx.Response(200, content=body.encode())


def _compat(response, token):
    client = OpenAICompatClient(base_url="https://example.com/v1", api_key="k", model="m")
    client._parse_stream_response(
        response, on_text_delta=None, provider_key="openai", cancellation_token=token
    )


def _responses(response, token):
    client = OpenAIResponsesClient(base_url="https://example.com/v1", api_key="k", model="m")
    client._parse_stream_response(
        response, on_text_delta=None, on_reasoning_delta=None, cancellation_token=token
    )


def _anthropic(response, token):
    AnthropicMessagesClient._parse_stream_response(
        response,
        on_text_delta=None,
        on_reasoning_delta=None,
        reasoning_is_summary=False,
        cancellation_token=token,
    )


def _gemini(response, token):
    GeminiGenerateContentClient._parse_stream_response(
        response, on_text_delta=None, on_reasoning_delta=None, cancellation_token=token
    )


def _compat_args(text):
    call = {"index": 0, "function": {"arguments": text}}
    return {"choices": [{"delta": {"tool_calls": [call]}}]}


def _anthropic_args(text):
    return {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": text},
    }


def _responses_args(text):
    return {
        "type": "response.function_call_arguments.delta",
        "output_index": 0,
        "item_id": "fc",
        "delta": text,
    }


def _gemini_thought(text):
    part = {"text": text, "thought": True}
    return {"candidates": [{"content": {"role": "model", "parts": [part]}}]}


@pytest.mark.parametrize(
    "parse, frame, quiet",
    [
        (_compat, _compat_args, {"choices": []}),
        (_anthropic, _anthropic_args, {"type": "ping"}),
        (_responses, _responses_args, {"type": "keepalive"}),
        (_gemini, _gemini_thought, None),
    ],
)
def test_private_stream_traffic_reaches_the_job(parse, frame, quiet):
    def notes(*events):
        token = _Token()
        # The turn may wrap the job's token; the note still has to arrive. The stream is cut
        # before its end, which each client reports in its own way.
        with pytest.raises(Exception):  # noqa: B017
            parse(_sse(*events, "cut"), CombinedCancellationToken(token, None))
        return token.notes

    assert notes(frame("αρχή"), frame(" μέση"), frame(" τέλος")) == 3
    if quiet is not None:
        assert notes(quiet, quiet) == 0
