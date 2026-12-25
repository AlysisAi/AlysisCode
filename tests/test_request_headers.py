from __future__ import annotations

from typing import Any

import httpx
import pytest

from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.gemini_interactions import GeminiInteractionsClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.request_headers import sendable_headers
from alysis_code.llm.types import LLMError

CLIENTS = [
    OpenAICompatClient,
    AnthropicMessagesClient,
    OpenAIResponsesClient,
    GeminiGenerateContentClient,
    GeminiInteractionsClient,
]


def _ask(client_class: Any, *, stream: bool, **options: Any) -> tuple[LLMError, list[Any], int]:
    requests: list[Any] = []
    sleeps: list[float] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(401, json={"error": {"message": "no"}})

    client = client_class(
        base_url="https://provider.example.test/v1",
        model="some-model",
        transport=httpx.MockTransport(answer),
        provider_sleep_fn=sleeps.append,
        **options,
    )
    with pytest.raises(LLMError) as caught:
        client.chat(messages=[{"role": "user", "content": "γεια"}], tools=None, stream=stream)
    return caught.value, requests, len(sleeps)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("key", ["secret-first\nsecret-second", "secret-κλειδί", "secret-\x00-key"])
@pytest.mark.parametrize("client_class", CLIENTS)
def test_a_key_that_cannot_be_sent_is_explained_at_once(
    client_class: Any, key: str, stream: bool
) -> None:
    if client_class is GeminiInteractionsClient and stream:
        pytest.skip("this client does not stream")
    error, requests, waits = _ask(client_class, api_key=key, stream=stream)

    assert waits == 0
    assert requests == []
    assert "saved API key" in str(error)
    assert "secret" not in str(error)
    assert getattr(error, "provider_error_code", None) == "invalid_api_key"


@pytest.mark.parametrize("client_class", CLIENTS)
def test_white_space_around_a_pasted_key_is_not_part_of_it(client_class: Any) -> None:
    _error, requests, _waits = _ask(client_class, api_key=" secret-key\r\n", stream=False)

    sent = [value for value in requests[0].headers.values() if "secret-key" in value]
    assert sent in (["secret-key"], ["Bearer secret-key"])


def test_another_header_is_named_without_its_value() -> None:
    with pytest.raises(LLMError, match="X-Team") as caught:
        sendable_headers({"X-Team": "ομάδα", "Authorization": "Bearer ok"})

    assert "ομάδα" not in str(caught.value)
