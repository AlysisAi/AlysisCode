"""The message a person sees for a failed model request names the provider's actual reason."""

from __future__ import annotations

import time
from datetime import datetime, timezone

import httpx
import pytest

from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm_error_display import friendly_llm_error_message


def _message(status: int, **response) -> str:
    return friendly_llm_error_message(
        OpenAICompatClient._error_from_response(httpx.Response(status, **response))
    )


def _utc(seconds_from_now: int) -> set[str]:
    now = time.time() + seconds_from_now
    return {
        datetime.fromtimestamp(now + drift, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        for drift in (-60, 0, 60)
    }


def test_used_up_plan_says_when_it_resets() -> None:
    error = {"type": "usage_limit_reached", "message": "The usage limit has been reached"}
    said = _message(429, json={"error": {**error, "resets_in_seconds": 9000}})
    assert "used up" in said
    assert any(when in said for when in _utc(9000)), said


def test_used_up_plan_without_a_reset_time_keeps_the_provider_words() -> None:
    words = "Usage limit reached for 5 hour. Your limit will reset at 2027-01-02 03:04:05"
    said = _message(429, json={"error": {"code": "1308", "message": words}})
    assert "used up" in said
    assert words in said


def test_long_wait_says_until_when_and_a_short_one_does_not() -> None:
    busy = {"error": {"message": "Slow down"}}
    said = _message(429, json=busy, headers={"Retry-After": "7200"})
    assert any(when in said for when in _utc(7200)), said
    assert "Wait a moment" in _message(429, json=busy, headers={"Retry-After": "20"})


@pytest.mark.parametrize(
    "response",
    [
        {"content": b""},
        {"html": "<html><head><title>502 Bad Gateway</title></head></html>"},
        {"text": "upstream connect error, reset reason: connection refused"},
        {"json": {"error": {"message": "Gateway timeout while waiting for a worker"}}},
        {"json": {"error": {"message": "The authentication service is down"}}},
    ],
)
def test_provider_outage_is_not_blamed_on_this_computer_or_the_key(response: dict) -> None:
    said = _message(502, **response)
    assert said.startswith("The model provider had a problem on its side (502)")
    assert "<" not in said and "/config" not in said


def test_refused_region_is_not_called_a_rejected_key() -> None:
    reason = "Country, region, or territory not supported"
    said = _message(403, json={"error": {"message": reason}})
    assert reason in said and "API key" not in said


@pytest.mark.parametrize("body", [{"content": b""}, {"json": {"error": {"message": "Forbidden"}}}])
def test_refused_key_is_still_called_one(body: dict) -> None:
    assert "API key was rejected (403)" in _message(403, **body)


def test_website_at_the_configured_address_is_named() -> None:
    said = _message(404, html="<!DOCTYPE html><html><body>Not Found</body></html>")
    assert "base URL" in said and "<" not in said


def test_status_answer_is_not_read_as_an_unreachable_provider() -> None:
    said = _message(404, json={"error": {"message": "model claude-dns does not exist"}})
    assert "does not exist" in said and "Can't reach" not in said


@pytest.mark.parametrize(
    "client",
    [
        OpenAICompatClient._error_from_response,
        OpenAIResponsesClient._llm_error_from_response,
        AnthropicMessagesClient._llm_error_from_response,
        GeminiGenerateContentClient._llm_error_from_response,
    ],
)
def test_hosted_plan_limit_says_when_it_resets_on_every_connection_type(client) -> None:
    words = "Weekly fair-use limit reached (300 credits in 7 days)."
    error = {"code": "plan_limit_reached", "type": "rate_limit_error", "message": words}
    said = friendly_llm_error_message(
        client(httpx.Response(429, json={"error": error}, headers={"Retry-After": "432000"}))
    )
    assert said.startswith(words)
    assert any(when in said for when in _utc(432000)), said
