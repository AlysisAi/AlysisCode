"""What people read when a model provider fails, for the kinds of failure a provider can have."""

from __future__ import annotations

import pytest

from alysis_code.failure_category import is_provider_throttling_error
from alysis_code.llm.types import LLMError, LLMStreamInterruptedError
from alysis_code.llm_error_display import friendly_llm_error_message

_PAGE = "<!DOCTYPE html>\n<html><head><title>{}</title></head><body>cf-ray</body></html>"


def _http(status: int, body: str) -> LLMError:
    error = LLMError(f"LLM error {status}: {body}")
    error.provider_status_code = status  # type: ignore[attr-defined]
    return error


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (500, '{"error":{"message":"upstream connect timeout"}}'),
        (502, _PAGE.format("502 Bad Gateway")),
        (503, '{"error":{"message":"connection refused by backend"}}'),
        (504, '{"error":{"message":"Το αίτημα έληξε: request timed out"}}'),
        (529, '{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'),
    ],
)
def test_a_provider_side_failure_is_not_blamed_on_the_persons_network(status: int, body: str):
    message = friendly_llm_error_message(_http(status, body))
    assert "provider had a problem" in message
    assert str(status) in message
    assert "/config" not in message
    assert "<" not in message


def test_a_web_page_is_named_as_such_and_never_dumped():
    message = friendly_llm_error_message(_http(404, _PAGE.format("Δεν βρέθηκε")))
    assert "web page (404)" in message
    assert "<html" not in message


@pytest.mark.parametrize(
    "reason",
    [
        "Country, region, or territory not supported",
        "Your organization must be verified to use this model",
        "Αυτό το μοντέλο δεν είναι διαθέσιμο στην περιοχή σας",
    ],
)
def test_a_403_keeps_the_providers_reason(reason: str):
    message = friendly_llm_error_message(_http(403, f'{{"error":{{"message":"{reason}"}}}}'))
    assert reason in message
    assert "key was rejected" not in message


@pytest.mark.parametrize(
    ("status", "body"),
    [(401, ""), (403, ""), (403, '{"error":{"message":"Invalid API key provided"}}')],
)
def test_a_refused_key_still_says_so(status: int, body: str):
    assert "API key was rejected" in friendly_llm_error_message(_http(status, body))


@pytest.mark.parametrize(
    "text",
    [
        "[Errno 11001] getaddrinfo failed",
        "[Errno 8] nodename nor servname provided, or not known",
        "[WinError 10061] Δεν ήταν δυνατή η σύνδεση, ο υπολογιστής προορισμού την αρνήθηκε",
        "[WinError 10065] Ein Socketvorgang bezog sich auf einen nicht verfügbaren Host",
    ],
)
def test_an_unreachable_provider_is_recognised_in_any_system_language(text: str):
    message = friendly_llm_error_message(LLMError(f"LLM request failed: {text}"))
    assert message.startswith("Can't reach the model provider")


def test_an_intercepted_secure_connection_is_explained():
    message = friendly_llm_error_message(
        LLMError("LLM request failed: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
    )
    assert "secure connection" in message
    assert "antivirus" in message


@pytest.mark.parametrize(
    "error",
    [
        LLMStreamInterruptedError("Gemini GenerateContent stream ended early"),
        LLMError("LLM request failed: Server disconnected without sending a response."),
    ],
)
def test_a_reply_cut_off_part_way_is_said_plainly(error: LLMError):
    assert "ended before the answer was complete" in friendly_llm_error_message(error)


def test_a_number_in_a_refused_request_is_not_a_rate_limit():
    refused = _http(400, '{"error":{"message":"max_tokens: 429 is below the minimum of 1024"}}')
    assert not is_provider_throttling_error(refused)
    assert is_provider_throttling_error(LLMError("LLM error 429: Too many requests"))
    assert is_provider_throttling_error(_http(429, "{}"))
