"""A chat goes on when it has seen more pictures, or larger ones, than one request may carry."""

from __future__ import annotations

import base64
import io
import json
import random
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from test_refused_images import _ANSWER, _ask, _client, _image, _user

from alysis_code.agent import llm_calls
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.image_input import bind_image_input, fitted_image_url
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.model_registry import (
    ALYSIS_GATEWAY_IMAGE_BYTES,
    ALYSIS_GATEWAY_IMAGE_LIMIT,
    ModelRegistry,
)


def _page(number: int) -> str:
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (number, 0, 0)).save(out, "PNG")
    return base64.b64encode(out.getvalue()).decode()


def _limited(client: Any, count: int | None, size: int | None) -> None:
    source = "official_provider_model_catalog:any"
    meta = SimpleNamespace(
        max_image_count=count,
        max_image_bytes=size,
        field_sources={"max_image_count": source, "max_image_bytes": source},
    )
    bind_image_input(client, meta)


@pytest.mark.parametrize(
    "client_type", [OpenAICompatClient, AnthropicMessagesClient, OpenAIResponsesClient]
)
def test_a_long_scan_is_read_past_the_image_limit(client_type: Any) -> None:
    pages = [_page(number) for number in range(33)]
    client, bodies = _client(client_type, lambda body: sum(page in body for page in pages) > 10)
    _limited(client, 10, None)
    history: list[dict[str, Any]] = []
    for number, page in enumerate(pages):
        history.append(_user(f"Σελίδα {number + 1}", page))
        assert _ask(client, history) == _ANSWER
        assert page in bodies[-1]
    assert len(bodies) == len(pages)  # never refused, so never sent twice
    assert json.dumps(llm_calls.IMAGE_LEFT_OUT_CONTENT)[1:-1] in bodies[-1]
    # Images leave in groups: most requests begin exactly as the one before.
    first_page = [next(n for n, page in enumerate(pages) if page in body) for body in bodies]
    assert len(set(first_page)) <= 6
    # The session keeps every page, and a page viewed again is sent again.
    assert history[0]["content"][0] == _image(pages[0])
    assert _ask(client, [*history, _user("Ξανά η πρώτη", pages[0])]) == _ANSWER
    assert pages[0] in bodies[-1]


@pytest.mark.parametrize("client_type", [OpenAICompatClient, AnthropicMessagesClient])
def test_as_many_new_images_as_fit_are_shown(client_type: Any) -> None:
    """A model that checks twelve letters at once sees ten of them, not seven."""
    pages = [_page(number) for number in range(16)]
    client, bodies = _client(client_type, lambda body: sum(page in body for page in pages) > 10)
    _limited(client, 10, None)

    def shown() -> list[int]:
        return [number for number, page in enumerate(pages) if page in bodies[-1]]

    history = [_user(f"Pismo {number + 1}", page) for number, page in enumerate(pages[:12])]
    assert _ask(client, history) == _ANSWER
    assert shown() == list(range(2, 12))
    # The next question brings no picture: the same ones stay, so the request begins as before.
    history += [{"role": "assistant", "content": _ANSWER}, {"role": "user", "content": "Dzięki"}]
    assert _ask(client, history) == _ANSWER
    assert shown() == list(range(2, 12))
    # What it has seen makes room for what is new.
    history += [_user(f"Pismo {number + 1}", pages[number]) for number in range(12, 16)]
    assert _ask(client, history) == _ANSWER
    assert shown() == list(range(10, 16))
    # The chat was shortened: there is room for all that are left, also for an old one.
    shorter = [_user("Pismo 1", pages[0]), *history[-4:]]
    assert _ask(client, shorter) == _ANSWER
    assert shown() == [0, 12, 13, 14, 15]
    assert len(bodies) == 4


def test_an_undeclared_limit_is_learned_from_the_refusal() -> None:
    pages = [_page(number) for number in range(12)]
    client, bodies = _client(
        OpenAICompatClient, lambda body: sum(page in body for page in pages) > 5
    )
    history: list[dict[str, Any]] = []
    for number, page in enumerate(pages):
        history.append(_user(f"第{number + 1}页", page))
        assert _ask(client, history) == _ANSWER
        assert page in bodies[-1]
    assert len(bodies) == len(pages) + 1  # refused once


def _photo(size: tuple[int, int], kind: str, **options: Any) -> str:
    noise = Image.frombytes("RGB", (64, 64), random.Random(7).randbytes(64 * 64 * 3))
    out = io.BytesIO()
    noise.resize(size).save(out, kind, **options)
    return f"data:image/{kind.lower()};base64," + base64.b64encode(out.getvalue()).decode()


@pytest.mark.parametrize("together", [True, False])
def test_large_photos_fit_a_request_when_the_model_declares_no_limit(together: bool) -> None:
    client, bodies = _client(OpenAICompatClient, lambda body: len(body) > 20 * 1024 * 1024)
    photos = [
        {"type": "image_url", "image_url": {"url": _photo((2400 + n, 1800), "JPEG", quality=100)}}
        for n in range(16)
    ]
    assert sum(len(photo["image_url"]["url"]) for photo in photos) > 20 * 1024 * 1024

    if together:
        messages = [
            {"role": "user", "content": [*photos, {"type": "text", "text": "Τι δείχνουν;"}]}
        ]
        assert _ask(client, messages) == _ANSWER
    else:
        messages = []
        for photo in photos:
            messages.append(
                {"role": "user", "content": [photo, {"type": "text", "text": "Κι αυτή;"}]}
            )
            assert _ask(client, messages) == _ANSWER

    assert len(bodies) == (1 if together else len(photos))  # never refused
    assert bodies[-1].count("data:image/") == len(photos)


@pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP"])
def test_a_photo_larger_than_a_request_may_carry_is_sent_smaller(kind: str) -> None:
    url = _photo((3000, 2000), kind)
    fitted = fitted_image_url(url, 200_000)
    head, _, data = fitted.partition(";base64,")
    assert head == "data:image/jpeg"
    raw = base64.b64decode(data)
    assert len(raw) <= 200_000
    with Image.open(io.BytesIO(raw)) as picture:
        assert picture.width / picture.height == pytest.approx(1.5, abs=0.01)


def test_a_turned_photo_stays_upright_when_made_smaller() -> None:
    exif = Image.Exif()
    exif[0x0112] = 6
    url = fitted_image_url(_photo((3000, 2000), "JPEG", exif=exif), 200_000)
    with Image.open(io.BytesIO(base64.b64decode(url.partition(",")[2]))) as picture:
        assert picture.height > picture.width


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/φωτο.png",
        "data:image/webp;base64,QUJD",
        f"data:image/png;base64,{_page(1)}",
    ],
)
def test_a_picture_that_fits_or_cannot_be_read_is_left_alone(url: str) -> None:
    assert fitted_image_url(url, 200_000) == url


def test_large_pictures_together_stay_within_the_declared_size() -> None:
    client, bodies = _client(OpenAICompatClient, lambda body: len(body) * 3 // 4 > 1_100_000)
    _limited(client, 10, 1_000_000)
    urls = [_photo((1500 + 10 * n, 1500), "PNG") for n in range(12)]
    history = [
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}
        for url in urls
    ]
    assert _ask(client, history) == _ANSWER
    assert len(bodies) == 1
    assert bodies[0].count("data:image/jpeg") >= 5
    assert history[0]["content"][0]["image_url"]["url"] == urls[0]


@pytest.mark.parametrize("model", ["gpt-6-luna", "claude-haiku-5-5", "deepseek-v4-pro"])
def test_every_model_of_the_account_declares_the_gateway_limits(model: str) -> None:
    cfg = AppConfig(model=model, base_url="https://api.alysiscode.com/v1")
    meta = ModelRegistry(cfg=cfg).get(model, include_provider_auth=False)
    assert (meta.max_image_count, meta.max_image_bytes) == (
        ALYSIS_GATEWAY_IMAGE_LIMIT,
        ALYSIS_GATEWAY_IMAGE_BYTES,
    )
