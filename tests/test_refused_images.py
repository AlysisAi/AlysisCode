"""A picture the provider refuses is left out and said so; it never blocks the chat."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image

from alysis_code.agent import llm_calls
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.provider_limits import ProviderRetrySettings
from alysis_code.llm.types import LLMError

_ANSWER = "Δεν είδα την εικόνα."


def _image(data: str) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}


def _user(text: str, *images: str) -> dict[str, Any]:
    return {"role": "user", "content": [*map(_image, images), {"type": "text", "text": text}]}


def _reply(client_type: Any) -> dict[str, Any]:
    if client_type is AnthropicMessagesClient:
        return {
            "role": "assistant",
            "content": [{"type": "text", "text": _ANSWER}],
            "stop_reason": "end_turn",
        }
    message = {"role": "assistant", "content": _ANSWER}
    if client_type is OpenAICompatClient:
        return {"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}
    output = [{**message, "type": "message", "content": [{"type": "output_text", "text": _ANSWER}]}]
    return {"id": "r", "status": "completed", "output": output}


def _client(client_type: Any, refuse: Any, status: int = 400) -> tuple[Any, list[str]]:
    """``refuse(body)`` decides which requests the provider rejects."""
    bodies: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        bodies.append(body)
        if refuse(body):
            return httpx.Response(status, json={"error": {"message": "Μη αποδεκτό αίτημα"}})
        return httpx.Response(200, json=_reply(client_type))

    client = client_type(
        base_url="https://example.com/v1",
        api_key="test",
        model="my-own-model",
        transport=httpx.MockTransport(handle),
        provider_retry_settings=ProviderRetrySettings(max_retries=0),
        provider_sleep_fn=lambda _seconds: None,
    )
    return client, bodies


def _ask(client: Any, messages: list[dict[str, Any]]) -> str:
    response = llm_calls._main_agent_chat(
        client=client, messages=messages, tools=None, stream=False, on_text_delta=None
    )
    return response.content


@pytest.mark.parametrize(
    "client_type", [OpenAICompatClient, AnthropicMessagesClient, OpenAIResponsesClient]
)
@pytest.mark.parametrize("status", [400, 404, 413, 422])
def test_a_model_that_takes_no_images_answers_without_them(client_type: Any, status: int) -> None:
    client, bodies = _client(client_type, lambda body: "QUJD" in body, status)
    history = [_user("Τι δείχνει;", "QUJD")]

    assert _ask(client, history) == _ANSWER
    assert "QUJD" in bodies[0]
    assert "QUJD" not in bodies[1]
    assert json.dumps(llm_calls.IMAGE_REFUSED_CONTENT)[1:-1] in bodies[1]
    # The chat goes on without offering the same picture again.
    assert _ask(client, [*history, _user("Εντάξει, πες γεια")]) == _ANSWER
    assert len(bodies) == 3
    # The session keeps it for another model.
    assert history[0]["content"][0] == _image("QUJD")


def test_a_server_error_blames_the_image_only_when_it_repeats() -> None:
    client, bodies = _client(OpenAICompatClient, lambda body: "QUJD" in body, 500)
    history = [_user("Τι δείχνει;", "QUJD")]
    with pytest.raises(LLMError):
        _ask(client, history)
    assert "QUJD" in bodies[-1]
    assert _ask(client, history) == _ANSWER
    assert "QUJD" not in bodies[-1]


def test_an_image_survives_a_server_error_that_passes() -> None:
    down = [True]
    client, bodies = _client(OpenAICompatClient, lambda _body: down[0], 500)
    history = [_user("Τι δείχνει;", "QUJD")]
    with pytest.raises(LLMError):
        _ask(client, history)
    down[0] = False
    assert _ask(client, history) == _ANSWER
    assert "QUJD" in bodies[-1]


def test_one_unreadable_image_does_not_take_the_others_away() -> None:
    client, bodies = _client(OpenAICompatClient, lambda body: "QkFE" in body)
    history = [_user("Πρώτη", "R09PRA==")]
    assert _ask(client, history) == _ANSWER
    history.append(_user("Δεύτερη", "QkFE"))
    assert _ask(client, history) == _ANSWER
    assert "R09PRA==" in bodies[-1] and "QkFE" not in bodies[-1]
    history.append(_user("Τρίτη", "TkVX"))
    assert _ask(client, history) == _ANSWER
    assert "R09PRA==" in bodies[-1] and "TkVX" in bodies[-1] and "QkFE" not in bodies[-1]


@pytest.mark.parametrize("bad", ["QkFE", "R09PRA==", "TkVX"])
def test_one_unreadable_image_among_several_new_ones_is_found(bad: str) -> None:
    client, bodies = _client(OpenAICompatClient, lambda body: bad in body)
    images = ["R09PRA==", "QkFE", "TkVX"]
    history = [_user("Σύγκρινε τις εικόνες", *images)]
    assert _ask(client, history) == _ANSWER
    assert [image for image in images if image in bodies[-1]] == [i for i in images if i != bad]
    asked = len(bodies)
    history.append(_user("Και τώρα;"))
    assert _ask(client, history) == _ANSWER
    assert len(bodies) == asked + 1


def test_a_reply_that_fails_after_the_picture_is_gone_is_reported_itself() -> None:
    from alysis_code.llm.types import LLMOutputLimitError, LLMResponse

    class Client:
        model = "my-own-model"

        def chat(self, *, messages, **_kwargs):
            if "QUJD" in json.dumps(messages):
                raise LLMError("LLM error 400: Μη αποδεκτό αίτημα")
            raise LLMOutputLimitError(LLMResponse(content="μισή", tool_calls=[], raw={}))

    with pytest.raises(LLMOutputLimitError):
        _ask(Client(), [_user("Τι δείχνει;", "QUJD")])


def _photo(number: int, width: int, height: int) -> dict[str, Any]:
    noise = Image.effect_noise((width, height), 60 + number)
    out = io.BytesIO()
    noise.convert("RGB").save(out, "JPEG", quality=92)
    url = "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()
    return {"type": "image_url", "image_url": {"url": url}}


def test_one_photo_keeps_its_detail_and_many_share_the_room() -> None:
    client = SimpleNamespace(model="m", _image_limits=("m", 10, 4 * 1024 * 1024))
    photos = [_photo(number, 1200, 1600) for number in range(6)]

    def sent(count: int) -> list[dict[str, Any]]:
        messages = [{"role": "user", "content": [photo]} for photo in photos[:count]]
        fitted = llm_calls._within_image_limits(client, messages)
        return [part for message in fitted for part in message["content"]]

    assert sent(1) == photos[:1]
    many = sent(6)
    assert all(part["type"] == "image_url" for part in many)
    assert sum(llm_calls._image_part_bytes(part) for part in many) <= 4 * 1024 * 1024
    # Another small step in the chat sends the earlier ones unchanged.
    assert sent(5)[:5] == many[:5]


def test_another_model_is_offered_the_image_again() -> None:
    client, bodies = _client(
        OpenAICompatClient, lambda body: "QUJD" in body and "my-own-model" in body
    )
    history = [_user("Τι δείχνει;", "QUJD")]
    assert _ask(client, history) == _ANSWER
    client.model = "one-that-sees"
    assert _ask(client, history) == _ANSWER
    assert "QUJD" in bodies[-1]


def test_a_refusal_about_something_else_is_reported_as_it_was() -> None:
    client, bodies = _client(OpenAICompatClient, lambda _body: True)
    with pytest.raises(LLMError, match="Μη αποδεκτό αίτημα"):
        _ask(client, [_user("Τι δείχνει;", "QUJD")])
    assert len(bodies) == 2


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_a_refusal_unrelated_to_the_request_is_not_tried_without_the_image(status: int) -> None:
    client, bodies = _client(OpenAICompatClient, lambda _body: True, status)
    with pytest.raises(LLMError):
        _ask(client, [_user("Τι δείχνει;", "QUJD")])
    assert len(bodies) == 1


def test_a_chat_survives_a_picture_its_model_cannot_take(tmp_path: Path) -> None:
    (tmp_path / "φωτο.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    client, bodies = _client(OpenAICompatClient, lambda body: "data:image" in body)
    session = create_session(
        cfg=AppConfig(model="my-own-model", routing_mode="code_only", stream=False),
        root=tmp_path,
        mode="readonly",
        yes=True,
        max_steps=2,
        no_log=True,
        api_key_override="test",
    )
    session.client = client
    try:
        assert session.run_turn("Τι δείχνει;", image_paths=["φωτο.png"]) == 0
        assert session.run_turn("Πες γεια") == 0
    finally:
        session.close()
    assert sum("data:image" in body for body in bodies) == 1
    assert "data:image" not in bodies[-1]
