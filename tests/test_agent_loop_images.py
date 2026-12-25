from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from alysis_code.agent_loop import _build_user_message, create_session
from alysis_code.config import AppConfig, ConfigError
from alysis_code.llm.openai_compat import LLMResponse


def test_build_user_message_with_image_hides_base64_in_logs(tmp_path: Path) -> None:
    image = tmp_path / "sample.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    message, log_payload = _build_user_message(
        root=tmp_path,
        instruction="describe this image",
        image_paths=["sample.png"],
    )

    assert message["role"] == "user"
    content = message["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "image_url"
    assert content[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert content[1]["type"] == "text"
    assert content[1]["text"].startswith("describe this image")
    assert "1 image attached" in content[1]["text"]
    assert "visual content" in content[1]["text"]

    assert log_payload["content"] == "describe this image"
    assert log_payload["images"][0]["path"] == os.fspath(image.resolve())
    assert "base64" not in json.dumps(log_payload)


def test_run_turn_with_image_adds_visual_input_hint(tmp_path: Path) -> None:
    image = tmp_path / "sample.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    captured: dict[str, list[dict[str, Any]]] = {}

    class _CaptureClient:
        model = "test-model"
        temperature = 0.2

        def chat(
            self,
            *,
            messages: list[dict[str, Any]],
            tools: list[dict[str, Any]] | None = None,
            stream: bool = False,
            on_text_delta: Any = None,
            temperature: float | None = None,
        ) -> LLMResponse:
            _ = tools, stream, on_text_delta, temperature
            captured["messages"] = messages
            return LLMResponse(content="I can inspect the attachment.", tool_calls=[], raw={})

    session = create_session(
        cfg=AppConfig(model="test-model", stream=False),
        root=tmp_path,
        mode="review",
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="override-key",
        verification_enabled=False,
    )
    session.client = _CaptureClient()  # type: ignore[assignment]

    try:
        assert session.run_turn("can you see the image?", image_paths=["sample.png"]) == 0
    finally:
        session.close()

    request_messages = captured["messages"]
    system_text = "\n".join(
        str(msg.get("content") or "") for msg in request_messages if msg.get("role") == "system"
    )
    assert "includes image attachment" in system_text
    assert "visual input" in system_text

    user_messages = [msg for msg in request_messages if msg.get("role") == "user"]
    image_message = next(
        msg for msg in reversed(user_messages) if isinstance(msg.get("content"), list)
    )
    content = image_message["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "image_url"
    assert content[1]["type"] == "text"
    assert "can you see the image?" in content[1]["text"]


def test_build_user_message_logs_plain_instruction_verbatim(tmp_path: Path) -> None:
    instruction = "Build a project.\n\n1. Inspect the repo\n2. Run the tests"

    message, log_payload = _build_user_message(
        root=tmp_path,
        instruction=instruction,
        image_paths=None,
    )

    assert message == {"role": "user", "content": instruction}
    assert log_payload == {"content": instruction}


def test_build_user_message_errors_for_missing_image(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Image file not found"):
        _build_user_message(root=tmp_path, instruction="hi", image_paths=["missing.png"])


def test_build_user_message_errors_for_non_image_file(tmp_path: Path) -> None:
    text_file = tmp_path / "note.txt"
    text_file.write_text("not an image", encoding="utf-8")

    with pytest.raises(ConfigError, match="Unsupported image type"):
        _build_user_message(root=tmp_path, instruction="hi", image_paths=["note.txt"])


@pytest.mark.parametrize(
    ("name", "image_format", "sent_as"),
    [
        ("λήψη.jpg", "WEBP", "webp"),
        ("photo.png", "JPEG", "jpeg"),
        ("shot.jpeg", "PNG", "png"),
        ("a.webp", "GIF", "png"),
    ],
)
def test_an_image_is_sent_as_what_it_is_not_as_its_name_says(
    tmp_path: Path, name: str, image_format: str, sent_as: str
) -> None:
    Image.new("RGB", (4, 4)).save(tmp_path / name, format=image_format)
    message, log_payload = _build_user_message(root=tmp_path, instruction="hi", image_paths=[name])
    media_type = f"image/{sent_as}"
    assert message["content"][0]["image_url"]["url"].startswith(f"data:{media_type};base64,")
    assert log_payload["images"][0]["mime"] == media_type


def _sent_picture(tmp_path: Path, name: str) -> tuple[str, bytes]:
    message, _ = _build_user_message(root=tmp_path, instruction="look", image_paths=[name])
    header, _, data = message["content"][0]["image_url"]["url"].partition(";base64,")
    return header.removeprefix("data:"), base64.b64decode(data)


@pytest.mark.parametrize("name", ["scan.tiff", "drawing.bmp", "clip.gif"])
def test_picture_formats_some_providers_refuse_are_sent_as_png(tmp_path: Path, name: str) -> None:
    Image.new("RGB", (6, 4), "red").save(tmp_path / name)

    mime, data = _sent_picture(tmp_path, name)

    assert mime == "image/png"
    with Image.open(io.BytesIO(data)) as sent:
        assert (sent.format, sent.size) == ("PNG", (6, 4))
        assert sent.convert("RGB").getpixel((0, 0)) == (255, 0, 0)


def test_picture_type_follows_its_bytes_not_its_name(tmp_path: Path) -> None:
    Image.new("RGB", (6, 4)).save(tmp_path / "shot.jpg", format="PNG")

    assert _sent_picture(tmp_path, "shot.jpg") == (
        "image/png",
        (tmp_path / "shot.jpg").read_bytes(),
    )


def test_picture_above_a_provider_limit_is_reduced(tmp_path: Path) -> None:
    # Noise barely compresses: this file is far above the 5 MB a provider takes.
    Image.effect_noise((3400, 2600), 80).save(tmp_path / "photo.png")
    Image.effect_noise((9000, 700), 80).save(tmp_path / "wide.png")
    assert (tmp_path / "photo.png").stat().st_size > 5 * 1024 * 1024

    for name in ("photo.png", "wide.png"):
        mime, data = _sent_picture(tmp_path, name)
        assert mime == "image/jpeg"
        assert len(base64.b64encode(data)) <= 5 * 1024 * 1024
        with Image.open(io.BytesIO(data)) as sent:
            assert max(sent.size) <= 3000


def test_picture_no_provider_could_read_is_refused_before_the_turn(tmp_path: Path) -> None:
    (tmp_path / "logo.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")

    with pytest.raises(ConfigError, match="Save it as PNG or JPEG"):
        _build_user_message(root=tmp_path, instruction="look", image_paths=["logo.svg"])


@pytest.mark.parametrize("kind", ["I;16", "I", "F"])
def test_a_picture_with_more_than_256_greys_keeps_what_it_shows(tmp_path: Path, kind: str) -> None:
    ramp = Image.linear_gradient("L").convert("F").point(lambda value: value * 200.0 + 0.0)
    if kind != "F":
        ramp = ramp.convert("I")
    if kind == "I;16":
        ramp = ramp.convert("I;16")
    ramp.save(tmp_path / "scan.tiff")

    _type, sent = _sent_picture(tmp_path, "scan.tiff")

    with Image.open(io.BytesIO(sent)) as shown:
        greys = shown.convert("L")
        assert greys.getextrema() == (0, 255)
        assert abs(greys.getpixel((128, 128)) - 128) <= 1


def test_a_tall_screenshot_just_over_the_limit_stays_readable(tmp_path: Path) -> None:
    Image.new("RGB", (1200, 8100), "white").save(tmp_path / "page.png")

    _type, sent = _sent_picture(tmp_path, "page.png")

    with Image.open(io.BytesIO(sent)) as shown:
        assert shown.height == 8000 and shown.width >= 1180
