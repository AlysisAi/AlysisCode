"""A provider's refusal is about the key only when it says so: a good key must not be refused for it."""

from __future__ import annotations

import json

import httpx
import pytest

from alysis_code.cli_impl.setup_wizard import _validate_api_key
from alysis_code.llm.openai_compat import _error_from_status_body
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.types import LLMError
from alysis_code.llm_error_display import friendly_llm_error_message
from alysis_code.profile_presets import get_preset, make_profile_from_preset

GOOGLE_KEY = {
    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
    "reason": "API_KEY_INVALID",
    "domain": "googleapis.com",
}


def _error(message: str, code: object = None, **more: object) -> dict:
    return {"error": {"message": message, "code": code, **more}}


def _check(preset_key: str, status: int, body: object):
    preset = get_preset(preset_key)
    answer = (
        httpx.Response(status, text=body, headers={"content-type": "text/html"})
        if isinstance(body, str)
        else httpx.Response(status, json=body)
    )
    return _validate_api_key(
        profile=make_profile_from_preset(preset, name=preset.key),
        api_key="test-key",
        suggested_models=tuple(preset.suggested_models),
        transport=httpx.MockTransport(lambda _request: answer),
    )


@pytest.mark.parametrize(
    ("preset_key", "status", "body"),
    [
        (
            "gemini",
            400,
            _error("Ungültiger Schlüssel.", 400, status="INVALID_ARGUMENT", details=[GOOGLE_KEY]),
        ),
        # Google's OpenAI-compatible API answers with a list of one.
        ("gemini-compat", 400, [_error("API key expired.", 400, details=[GOOGLE_KEY])]),
        (
            "gemini",
            403,
            _error("Your API key was reported as leaked.", 403, status="PERMISSION_DENIED"),
        ),
        ("xai", 400, {"code": "Invalid argument", "error": "Incorrect API key provided: k***y."}),
        ("custom-like", 403, _error("This api_key is revoked", "forbidden")),
        ("anthropic", 401, _error("x", type="authentication_error")),
        ("openai-responses", 401, _error("μη έγκυρο κλειδί", "unknown_code")),
        ("deepseek", 403, ""),
    ],
)
def test_a_refused_key_is_refused_whatever_status_comes_with_it(
    preset_key: str, status: int, body: object
) -> None:
    result = _check("mistral" if preset_key == "custom-like" else preset_key, status, body)
    assert (result.status, result.reason) == ("failed", "")
    assert f"HTTP {status}" in result.message


@pytest.mark.parametrize(
    ("preset_key", "status", "body", "expected", "reason"),
    [
        (
            "openai-responses",
            403,
            _error("Project `p` does not have access to model `m`", "model_not_found"),
            "model_not_found",
            "model_not_found",
        ),
        ("openai-responses", 404, _error("x", "model_not_found"), "model_not_found", None),
        ("zai", 400, _error("模型不存在", "1211"), "model_not_found", None),
        (
            "openai-responses",
            403,
            _error("Country, region, or territory not supported", "unsupported_country"),
            "inconclusive",
            "not_allowed",
        ),
        (
            "groq",
            403,
            _error("The model `m` is blocked at the organization level."),
            "inconclusive",
            "not_allowed",
        ),
        (
            "mistral",
            403,
            "<html><title>Forbidden</title>Unauthorized</html>",
            "inconclusive",
            "not_allowed",
        ),
        (
            "xai",
            403,
            {"code": "x", "error": "Your team doesn't have any credits or licenses yet."},
            "inconclusive",
            "no_credit",
        ),
        ("deepseek", 402, _error("余额不足"), "inconclusive", "no_credit"),
        ("openrouter", 404, "<html>Not here</html>", "inconclusive", "address_not_found"),
        ("mistral", 200, "<html>Welcome</html>", "inconclusive", "address_not_found"),
        ("mistral", 503, _error("busy"), "inconclusive", ""),
    ],
)
def test_a_good_key_is_not_refused_for_another_reason(
    preset_key: str, status: int, body: object, expected: str, reason: str | None
) -> None:
    result = _check(preset_key, status, body)
    assert result.status == expected
    assert result.reason == (expected if reason is None else reason)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ConnectError, "unreachable"),
        (httpx.ConnectTimeout, "unreachable"),
        (httpx.ReadTimeout, ""),
        (httpx.RemoteProtocolError, ""),
    ],
)
def test_a_missing_answer_says_nothing_about_the_key(
    failure: type[httpx.TransportError], reason: str
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise failure("no answer", request=request)

    preset = get_preset("mistral")
    result = _validate_api_key(
        profile=make_profile_from_preset(preset, name=preset.key),
        api_key="test-key",
        suggested_models=tuple(preset.suggested_models),
        transport=httpx.MockTransport(refuse),
    )
    assert (result.status, result.reason) == ("inconclusive", reason)


@pytest.mark.parametrize(
    ("provider", "body", "code"),
    [
        (None, '{"code": "x", "error": "Incorrect API key provided: k***y."}', "invalid_api_key"),
        ("zai", '{"error": {"code": "1211", "message": "模型不存在"}}', "model_not_found"),
    ],
)
def test_the_text_of_an_error_names_a_cause_the_service_gave_in_its_own_way(
    provider: str | None, body: str, code: str
) -> None:
    error = _error_from_status_body(status_code=400, body=body, provider=provider)
    assert str(error).startswith(f"LLM error 400: {code}: ")
    assert error.provider_error_code == code


def _responses_error(status: int, body: object) -> LLMError:
    client = OpenAIResponsesClient(
        base_url="https://models.example/v1",
        api_key="k",
        model="m",
        transport=httpx.MockTransport(lambda _request: httpx.Response(status, json=body)),
    )
    with pytest.raises(LLMError) as failure:
        client.chat(messages=[{"role": "user", "content": "hello"}])
    return failure.value


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, {"detail": "The 'm' model is not supported when using X with a Y account."}),
        (400, {"detail": "The 'm' model requires a newer version of X. Please upgrade."}),
        (403, {"error": {"message": "This model is not available in your region."}}),
        (
            400,
            {"error": {"message": "The model is not supported.", "type": "invalid_request_error"}},
        ),
    ],
)
def test_a_model_the_account_cannot_use_is_named(status: int, body: object) -> None:
    for error in (
        _responses_error(status, body),
        _error_from_status_body(status_code=status, body=json.dumps(body)),
    ):
        assert error.provider_error_code == "model_not_found"
        assert str(error).startswith(f"LLM error {status}: model_not_found: ")


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "This model does not support tools."),
        (400, "Parameter 'x' is not supported with this model."),
        (429, "The model is not available right now."),
        (503, "The model is not available right now."),
    ],
)
def test_another_refusal_is_not_about_the_model(status: int, message: str) -> None:
    body = json.dumps({"error": {"message": message, "type": "invalid_request_error"}})
    error = _error_from_status_body(status_code=status, body=body)
    assert error.provider_error_code != "model_not_found"
    assert "model_not_found" not in str(error)


def test_a_cause_the_service_named_itself_keeps_its_answer_as_it_was() -> None:
    body = '{"error": {"message": "No.", "code": "invalid_api_key"}}'
    assert str(_error_from_status_body(status_code=401, body=body)) == f"LLM error 401: {body}"
    refused = _error_from_status_body(status_code=401, body=body)
    assert friendly_llm_error_message(refused).startswith("Your API key was rejected")
    other = '{"error": {"message": "No."}}'
    assert str(_error_from_status_body(status_code=400, body=other)) == f"LLM error 400: {other}"
