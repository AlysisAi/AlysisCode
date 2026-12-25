"""What people read when a request is longer than the model takes."""

from __future__ import annotations

import pytest

from alysis_code.llm.openai_compat import LLMError
from alysis_code.llm_error_display import classify_llm_error_display, friendly_llm_error_message


def _coded(message: str) -> LLMError:
    error = LLMError(message)
    error.provider_response_code = "context_length_exceeded"
    return error


@pytest.mark.parametrize(
    "error",
    (
        _coded("Context length exceeded. The request leaves no room for a valid reply."),
        LLMError(
            'LLM error 400: {"error":{"message":"prompt is too long: 210000 tokens > '
            '200000 maximum"}}'
        ),
        LLMError(
            "LLM error 400: request (40210 tokens) exceeds the available context size "
            "(32768 tokens), try increasing it"
        ),
        _coded(
            'LLM error 400: {"error":{"message":"已超出上下文。","code":"context_length_exceeded"}}'
        ),
    ),
)
def test_a_request_that_is_too_long_says_what_to_do(error: LLMError) -> None:
    shown = friendly_llm_error_message(error)
    assert "longer than the selected model can read" in shown
    assert "larger context window" in shown
    # The text is rendered again by some surfaces and must not change.
    assert friendly_llm_error_message(shown) == shown
    display = classify_llm_error_display(shown)
    assert display.title == "Request Too Long"
    # Nothing is wrong with the connection or the key.
    assert not any("network" in line for line in display.guidance_lines)


@pytest.mark.parametrize(
    "message",
    (
        "LLM error 401: the request token is invalid",
        "LLM error 429: rate limit exceeded",
        "LLM error 400: too many images in the request",
    ),
)
def test_other_refusals_are_not_called_too_long(message: str) -> None:
    shown = friendly_llm_error_message(LLMError(message))
    assert "larger context window" not in shown
    assert classify_llm_error_display(shown).title != "Request Too Long"
