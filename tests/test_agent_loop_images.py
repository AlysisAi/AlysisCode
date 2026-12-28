from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from alysis_code.agent.llm_calls import IMAGE_INPUT_UNSUPPORTED_CONTENT
from alysis_code.agent_loop import _build_user_message, create_session
from alysis_code.config import AppConfig, ConfigError
from alysis_code.llm.openai_compat import LLMResponse


def test_build_user_message_with_image_hides_base64_in_logs(tmp_path: Path) -> None:
    image = tmp_path / "sample.png"
    Image.new("RGB", (4, 4)).save(image)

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


@pytest.mark.parametrize("sees", [True, False])
def test_only_a_model_that_sees_the_image_is_told_to_use_it(tmp_path: Path, sees: bool) -> None:
    image = tmp_path / "sample.png"
    Image.new("RGB", (4, 4000)).save(image)
    captured: dict[str, list[dict[str, Any]]] = {}

    class _CaptureClient:
        model = "test-model"
        temperature = 0.2
        _text_only_model = None if sees else "test-model"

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
    assert ("includes image attachment" in system_text) is sees
    assert ("visual input" in system_text) is sees

    user_messages = [msg for msg in request_messages if msg.get("role") == "user"]
    image_message = next(
        msg for msg in reversed(user_messages) if isinstance(msg.get("content"), list)
    )
    content = image_message["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == ("image_url" if sees else "text")
    assert content[1]["type"] == "text"
    if sees:
        assert "Use the visual content" in content[1]["text"]
        assert "4 x 4000 pixels" in content[1]["text"]
    else:
        assert content[0]["text"] == IMAGE_INPUT_UNSUPPORTED_CONTENT
        # Only where the file is: a tool can still change a picture the model doesn't see.
        asked, _, files = content[1]["text"].partition("\n\n")
        assert asked == "can you see the image?"
        assert files.startswith("[For a tool that needs the file") and "\n" not in files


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


def _damaged(kind: str, fault: str) -> bytes:
    picture = io.BytesIO()
    Image.effect_noise((300, 200), 80).convert("RGB").save(picture, format=kind)
    raw = picture.getvalue()
    middle = len(raw) // 2
    return {
        "cut off": raw[:middle],
        "zeros": raw[:middle] + bytes(len(raw) - middle),
        "changed": raw[:middle] + bytes(byte ^ 0x5A for byte in raw[middle : middle + 40]),
        "only a header": raw[:40],
        "not a picture": b"<svg xmlns='http://www.w3.org/2000/svg'/>",
    }[fault]


@pytest.mark.parametrize(
    ("name", "kind", "fault"),
    [
        ("στιγμιότυπο.png", "PNG", "cut off"),
        ("Bild.png", "PNG", "zeros"),
        ("图片.png", "PNG", "changed"),
        ("scan.webp", "WEBP", "cut off"),
        ("scan.tiff", "TIFF", "cut off"),
        ("photo.jpg", "JPEG", "only a header"),
        ("logo.svg", "PNG", "not a picture"),
    ],
)
def test_a_picture_that_cannot_be_opened_is_named_and_the_rest_is_sent(
    tmp_path: Path, name: str, kind: str, fault: str
) -> None:
    (tmp_path / name).write_bytes(_damaged(kind, fault))
    for good in ("a.png", "b.jpg"):
        Image.new("RGB", (6, 4), "red").save(tmp_path / good)

    message, log = _build_user_message(
        root=tmp_path, instruction="Τι δείχνουν;", image_paths=["a.png", name, "b.jpg"]
    )
    alone, _ = _build_user_message(root=tmp_path, instruction="Was ist das?", image_paths=[name])

    *pictures, text = message["content"]
    assert [part["type"] for part in pictures] == ["image_url", "image_url"]
    assert text["text"].startswith("Τι δείχνουν;")
    told, files = text["text"].split("[For a tool that needs the file")
    assert name in told and "a.png" not in told
    # Numbered as the model sees them: the damaged one is not among them.
    assert files.endswith('image 1 is "a.png", image 2 is "b.jpg".]')
    assert "2 images attached" in text["text"]
    assert [Path(entry["path"]).name for entry in log["images"]] == ["a.png", name, "b.jpg"]
    [only] = alone["content"]
    assert only["text"].startswith("Was ist das?") and name in only["text"]
    assert "Attachment context" not in only["text"]


@pytest.mark.parametrize("missing", [4, 12])
def test_a_png_that_only_lost_its_last_bytes_is_sent_repaired(tmp_path: Path, missing: int) -> None:
    whole = io.BytesIO()
    Image.effect_noise((60, 40), 80).save(whole, format="PNG")
    (tmp_path / "shot.png").write_bytes(whole.getvalue()[:-missing])

    mime, data = _sent_picture(tmp_path, "shot.png")

    assert mime == "image/png"
    with Image.open(io.BytesIO(data)) as sent:
        sent.verify()
    with Image.open(io.BytesIO(data)) as sent, Image.open(whole) as original:
        assert sent.tobytes() == original.tobytes()


def test_a_photo_that_ends_early_is_still_sent(tmp_path: Path) -> None:
    (tmp_path / "photo.jpg").write_bytes(_damaged("JPEG", "cut off"))

    assert _sent_picture(tmp_path, "photo.jpg") == (
        "image/jpeg",
        (tmp_path / "photo.jpg").read_bytes(),
    )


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


def _sent_text(tmp_path: Path, *names: str) -> str:
    message, _ = _build_user_message(root=tmp_path, instruction="look", image_paths=list(names))
    return message["content"][-1]["text"]


def test_a_picture_seen_smaller_or_in_part_says_so_and_how_to_look_closer(tmp_path: Path) -> None:
    Image.new("RGB", (900, 20_000), "white").save(tmp_path / "στιγμιότυπο.png")
    turned = Image.Exif()
    turned[0x0112] = 6
    Image.new("RGB", (4000, 3000)).save(tmp_path / "photo.jpg", exif=turned)
    pages = [Image.new("L", (200, 300), grey) for grey in (0, 90, 180)]
    pages[0].save(tmp_path / "fax.tiff", save_all=True, append_images=pages[1:])
    Image.new("RGB", (1600, 1200)).save(tmp_path / "small.png")

    text = _sent_text(tmp_path, "στιγμιότυπο.png", "photo.jpg", "fax.tiff", "small.png")

    assert "- στιγμιότυπο.png: 900 x 20000 pixels\n" in text
    assert "- photo.jpg: 3000 x 4000 pixels\n" in text
    assert (
        "- fax.tiff: 200 x 300 pixels, 3 frames or pages, of which you see only the first" in text
    )
    assert "crop [left, top, right, bottom]" in text
    assert "small.png" not in text.split("[For a tool that needs the file")[0]


def test_an_owl_hears_too_that_it_sees_a_picture_smaller_than_it_is(tmp_path: Path) -> None:
    Image.new("RGB", (900, 20_000), "white").save(tmp_path / "στιγμιότυπο.png")
    message, _ = _build_user_message(
        root=tmp_path, instruction="look", image_paths=["στιγμιότυπο.png"], owl_authored=True
    )
    assert "- στιγμιότυπο.png: 900 x 20000 pixels\n" in message["content"][-1]["text"]


def test_a_photo_straight_from_a_camera_is_taken(tmp_path: Path) -> None:
    Image.effect_noise((4200, 3200), 80).save(tmp_path / "camera.png")
    assert (tmp_path / "camera.png").stat().st_size > 10 * 1024 * 1024

    mime, _data = _sent_picture(tmp_path, "camera.png")

    assert mime == "image/jpeg"
