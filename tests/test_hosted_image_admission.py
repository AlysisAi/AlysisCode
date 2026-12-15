"""Hosted Chat image admission is independent of token usage and the HTTP byte cap."""

import base64
import io
import json

import httpx
import pytest
from PIL import Image

from alysis_code.llm.hosted_request_limits import (
    hosted_chat_capacity_ratio,
    hosted_chat_input_bound,
    validate_hosted_chat_capacity,
)
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.types import LLMError


def image_url(fmt, size):
    out = io.BytesIO()
    Image.new("RGB", size, "green").save(out, format=fmt)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(out.getvalue()).decode()


def messages(*urls):
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Φως 光"},
                *[
                    {"type": "image_url", "image_url": {"url": url, "detail": "auto"}}
                    for url in urls
                ],
            ],
        }
    ]


@pytest.mark.parametrize(
    "model",
    ["mistral-large-4", "minimax-m3.1-flash", "glm-5.3-flash", "kimi-k3", "deepseek-v4.1-flash"],
)
def test_hosted_native_chat_counts_image_geometry_and_sends_originals(model):
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    client = OpenAICompatClient(
        base_url="https://gateway.test/v1",
        api_key="fixture",
        model=model,
        provider_key="alysis",
        transport=httpx.MockTransport(respond),
    )
    small = messages(image_url("PNG", (1, 1)))
    mixed = messages(image_url("JPEG", (1280, 720)), image_url("GIF", (640, 479)))
    for history, expected in [
        (small, 4097),
        (messages(image_url("PNG", (9, 17))), 4102),
        (mixed, 27392),
    ]:
        client.chat(messages=history, temperature=0.2, max_tokens=2048)
        body = sent[-1]
        assert body["messages"] == history
        projected = {
            **body,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        history[0]["content"][0],
                        *[{"type": "text", "text": "[image]"} for _ in history[0]["content"][1:]],
                    ],
                }
            ],
        }
        assert hosted_chat_input_bound(body) == hosted_chat_input_bound(projected) + expected
    assert client.request_capacity_ratio(messages=mixed) > client.request_capacity_ratio(
        messages=small
    )
    # The geometry bound is independent of the provider token estimate.
    assert (
        client.count_input_tokens(messages=small).input_tokens
        == client.count_input_tokens(messages=messages(image_url("PNG", (1280, 720)))).input_tokens
    )


def test_hosted_image_can_exceed_admission_with_small_wire_body():
    url = image_url("PNG", (4096, 4096))
    payload = {"model": "mistral-large-4", "messages": messages(*([url] * 4))}
    assert len(json.dumps(payload)) < 1024 * 1024
    assert hosted_chat_capacity_ratio(payload) > 1
    with pytest.raises(LLMError, match="context_length_exceeded"):
        validate_hosted_chat_capacity(payload)


def test_hosted_wire_byte_limit_still_includes_image_data(monkeypatch):
    payload = {"model": "mistral-large-4", "messages": messages(image_url("PNG", (9, 17)))}
    wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    monkeypatch.setattr("alysis_code.llm.hosted_request_limits.MAX_BODY_BYTES", len(wire) - 1)
    assert hosted_chat_capacity_ratio(payload) > 1
    with pytest.raises(LLMError, match="hosted_request_too_large"):
        validate_hosted_chat_capacity(payload)


def test_assisted_model_gets_a_description_instead_of_native_pixels():
    def bound(size):
        return hosted_chat_input_bound(
            {"model": "reflection-beam", "messages": messages(image_url("PNG", size))}
        )

    assert bound((1, 1)) == bound((1280, 720))


@pytest.mark.parametrize(
    "url",
    [
        None,
        "https://example.invalid/a.png",
        "data:image/png;base64,abc",
        "data:image/jpeg;base64,/9j/AA==",
        "data:image/jpeg;base64,/9j/////",
        "data:image/unknown;base64,AAAA",
    ],
)
def test_unmeasurable_images_leave_validation_to_gateway_without_reading_urls(url):
    payload = {"model": "mistral-large-4", "messages": messages(url)}
    assert 0 < hosted_chat_capacity_ratio(payload) < 1
    validate_hosted_chat_capacity(payload)
