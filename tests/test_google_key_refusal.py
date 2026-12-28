"""Google answers a wrong, deleted or expired key with HTTP 400, like a malformed request."""

from __future__ import annotations

import httpx
import pytest

from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.gemini_interactions import GeminiInteractionsClient
from alysis_code.llm.types import LLMError
from alysis_code.llm_error_display import friendly_llm_error_message

INFO = "type.googleapis.com/google.rpc.ErrorInfo"
MESSAGES = ["API key not valid. Please pass a valid API key.", "Το κλειδί έληξε.", "密钥无效。"]


def _error(message: str, *details: object) -> dict:
    return {
        "error": {
            "code": 400,
            "message": message,
            "status": "INVALID_ARGUMENT",
            "details": list(details),
        }
    }


@pytest.mark.parametrize("message", MESSAGES)
@pytest.mark.parametrize("client", [GeminiGenerateContentClient, GeminiInteractionsClient])
def test_a_refused_key_is_named_whatever_the_message_says(client: type, message: str) -> None:
    locale = {"@type": "type.googleapis.com/google.rpc.LocalizedMessage", "message": message}
    info = {"@type": INFO, "reason": "API_KEY_INVALID", "domain": "googleapis.com"}
    error = client._llm_error_from_response(httpx.Response(400, json=_error(message, locale, info)))
    assert error.provider_error_code == "invalid_api_key"
    assert f"API_KEY_INVALID: {message}" in str(error)
    assert friendly_llm_error_message(error).startswith("Your API key was rejected")


@pytest.mark.parametrize(
    "details",
    [
        (),
        ({"@type": INFO, "reason": "SOMETHING_ELSE"},),
        ({"@type": "type.googleapis.com/google.rpc.Help", "reason": "API_KEY_INVALID"},),
        ("API_KEY_INVALID", None, {"@type": INFO, "reason": ["API_KEY_INVALID"]}),
        ({"@type": INFO, "reason": "not a reason\nsecond line"},),
    ],
)
def test_nothing_else_is_taken_for_a_refused_key(details: tuple) -> None:
    body = _error("API key not valid. Please pass a valid API key.", *details)
    error = GeminiGenerateContentClient._llm_error_from_response(httpx.Response(400, json=body))
    assert getattr(error, "provider_error_code", None) != "invalid_api_key"
    assert "\n" not in str(error)


def test_a_refused_key_inside_a_stream_is_named_and_not_asked_again() -> None:
    requests: list[httpx.Request] = []
    info = {"@type": INFO, "reason": "API_KEY_INVALID"}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(400, json=_error(MESSAGES[0], info))

    client = GeminiGenerateContentClient(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        model="test-model",
        api_key="test-not-a-real-key",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(LLMError) as caught:
        client.chat(messages=[{"role": "user", "content": "γεια"}], stream=True)
    assert caught.value.provider_error_code == "invalid_api_key"
    assert len(requests) == 1
