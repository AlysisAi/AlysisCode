from __future__ import annotations

import base64
import builtins
import io
import json
import os
import struct
import zlib
from email.parser import BytesParser
from email.policy import HTTP
from pathlib import Path

import httpx
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from alysis_code.config import AppConfig, ConfigError, set_config_value
from alysis_code.tools.image_generation import (
    ImageEndpoint,
    ImageGenerationError,
    _bounded_response,
    generate_images,
    plan_image_output_paths,
)
from alysis_code.tools.picture_notes import without_notes


def _png_bytes(*, size: tuple[int, int] = (7, 5)) -> bytes:
    output = io.BytesIO()
    Image.new("RGBA", size, (12, 34, 56, 128)).save(output, format="PNG")
    return output.getvalue()


def _enabled_config(**overrides: object) -> AppConfig:
    settings: dict[str, object] = {
        "enabled": True,
        "model": "gpt-image-test",
        "base_url": "https://images.example.test/v1",
    }
    settings.update(overrides)
    return AppConfig(model="text-model", image_generation=settings)


def test_plan_image_output_paths_is_workspace_bounded_and_deterministic(
    tmp_path: Path,
) -> None:
    planned = plan_image_output_paths(
        root=tmp_path,
        output_path="src/assets/hero.webp",
        count=3,
    )

    assert [relative for _path, relative in planned] == [
        "src/assets/hero-1.webp",
        "src/assets/hero-2.webp",
        "src/assets/hero-3.webp",
    ]
    assert all(path.is_relative_to(tmp_path) for path, _relative in planned)

    with pytest.raises(ImageGenerationError, match="escapes the workspace"):
        plan_image_output_paths(root=tmp_path, output_path="../hero.png", count=1)
    with pytest.raises(ImageGenerationError, match="must end in"):
        plan_image_output_paths(root=tmp_path, output_path="hero.svg", count=1)
    with pytest.raises(ImageGenerationError, match="integer from 1 to 4"):
        plan_image_output_paths(root=tmp_path, output_path="hero.png", count=True)


def test_generate_images_writes_validated_new_assets_and_returns_metadata(
    tmp_path: Path,
) -> None:
    raw_png = _png_bytes(size=(11, 9))
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(
            200,
            headers={"x-request-id": "image-request-123"},
            json={
                "data": [
                    {
                        "b64_json": base64.b64encode(raw_png).decode("ascii"),
                        "revised_prompt": "A refined production prompt",
                    }
                ],
                "usage": {"total_tokens": 42},
            },
        )

    result = generate_images(
        root=tmp_path,
        cfg=_enabled_config(),
        fallback_api_key="sk-test-image-credential-123456",
        prompt="A quiet geometric product illustration; no words or logos.",
        output_path="web/assets/empty-state.png",
        size="1024x1024",
        quality="high",
        background="transparent",
        transport=httpx.MockTransport(handler),
    )

    assert seen["url"] == "https://images.example.test/v1/images/generations"
    assert seen["authorization"] == "Bearer sk-test-image-credential-123456"
    assert result["status"] == "succeeded"
    assert result["output_paths"] == ["web/assets/empty-state.png"]
    assert result["provider_request_id"] == "image-request-123"
    assert result["provider_usage"] == {"total_tokens": 42}
    assert result["images"][0]["width"] == 11
    assert result["images"][0]["height"] == 9
    assert result["images"][0]["format"] == "png"
    assert result["images"][0]["has_alpha"] is True
    assert len(result["images"][0]["sha256"]) == 64
    assert (tmp_path / "web/assets/empty-state.png").is_file()
    with Image.open(tmp_path / "web/assets/empty-state.png") as generated:
        assert generated.size == (11, 9)
        assert generated.format == "PNG"


def test_generate_images_requires_decoder_before_provider_request(tmp_path, monkeypatch) -> None:
    original_import = builtins.__import__
    requests = []

    def without_decoder(name, *args, **kwargs):
        if name == "PIL":
            raise ImportError("image decoder unavailable")
        return original_import(name, *args, **kwargs)

    def handler(request):
        requests.append(request)
        return httpx.Response(500)

    monkeypatch.setattr(builtins, "__import__", without_decoder)
    with pytest.raises(ImportError, match="image decoder unavailable"):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="fixture-only",
            prompt="A synthetic test image",
            output_path="image.png",
            transport=httpx.MockTransport(handler),
        )
    assert requests == []
    assert not (tmp_path / "image.png").exists()


def test_partial_publication_retains_output_without_host_path_rollback(tmp_path, monkeypatch):
    raw = _png_bytes()
    calls = []

    def publish(target, payload):
        if calls:
            raise OSError("synthetic second publication failure")
        target.write_bytes(payload)
        calls.append(target)

    def forbidden_unlink(*args, **kwargs):
        raise AssertionError("published pathname must not be deleted by the host")

    monkeypatch.setattr(Path, "unlink", forbidden_unlink)
    with pytest.raises(
        ImageGenerationError, match="already-created outputs were retained: image-1.png"
    ):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="synthetic",
            prompt="synthetic",
            output_path="image.png",
            count=2,
            publish=publish,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, json={"data": [{"b64_json": base64.b64encode(raw).decode()}] * 2}
                )
            ),
        )
    assert calls[0].is_file()
    monkeypatch.undo()  # the fixtures clean up their own files


def test_generate_images_never_calls_provider_when_output_exists(tmp_path: Path) -> None:
    target = tmp_path / "assets/existing.png"
    target.parent.mkdir(parents=True)
    target.write_bytes(_png_bytes())
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    with pytest.raises(ImageGenerationError, match="Refusing to overwrite"):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="test-key",
            prompt="Anything",
            output_path="assets/existing.png",
            transport=httpx.MockTransport(handler),
        )

    assert called is False


def test_generate_images_rejects_invalid_provider_bytes_without_partial_file(
    tmp_path: Path,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(b"not-an-image").decode()}]},
        )

    with pytest.raises(ImageGenerationError, match="invalid or unsupported"):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="test-key",
            prompt="Anything",
            output_path="assets/broken.png",
            transport=httpx.MockTransport(handler),
        )

    assert not (tmp_path / "assets/broken.png").exists()


def test_generate_images_redacts_provider_errors(tmp_path: Path) -> None:
    leaked = "sk-provider-secret-1234567890"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": f"bad key {leaked}"}})

    with pytest.raises(ImageGenerationError) as raised:
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="test-key",
            prompt="Anything",
            output_path="assets/rejected.png",
            transport=httpx.MockTransport(handler),
        )

    assert leaked not in str(raised.value)
    assert "[REDACTED]" in str(raised.value)


def test_an_edit_sends_the_picture_to_the_edit_endpoint_of_the_connection(tmp_path: Path) -> None:
    source = _png_bytes(size=(6, 6))
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["extra"] = request.headers.get("x-connection-header")
        seen["content_type"] = request.headers.get("content-type")
        seen["body"] = request.content
        edited = _png_bytes(size=(9, 9))
        return httpx.Response(
            200, json={"data": [{"b64_json": base64.b64encode(edited).decode("ascii")}]}
        )

    prompt = "Κάνε το φόντο μπλε · 把背景改成蓝色"
    result = generate_images(
        root=tmp_path,
        # No image-specific endpoint or key: the connection's own are used.
        cfg=_enabled_config(base_url=None),
        fallback_api_key=None,
        prompt=prompt,
        output_path="edited.webp",
        connection=ImageEndpoint(
            base_url="https://connection.example.test/v1/",
            api_key="connection-key",
            extra_headers={"X-Connection-Header": "kept"},
        ),
        source_image=source,
        transport=httpx.MockTransport(handler),
    )

    assert seen["url"] == "https://connection.example.test/v1/images/edits"
    assert seen["authorization"] == "Bearer connection-key"
    assert seen["extra"] == "kept"
    assert str(seen["content_type"]).startswith("multipart/form-data")
    body = bytes(seen["body"])  # type: ignore[arg-type]
    assert source in body and prompt.encode("utf-8") in body
    assert b'filename="image.png"' in body and b"image/png" in body
    assert result["images"][0]["format"] == "webp"
    assert (tmp_path / "edited.webp").is_file()


def test_an_edit_refuses_a_source_that_is_not_a_picture_before_any_request(
    tmp_path: Path,
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    with pytest.raises(ImageGenerationError, match="not a readable image"):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="fixture-only",
            prompt="Anything",
            output_path="edited.png",
            source_image=b"plain text, not a picture",
            transport=httpx.MockTransport(handler),
        )
    assert requests == []


def _sent_to_change(tmp_path: Path, source: bytes, **settings: object) -> tuple[bytes, str]:
    """The picture and its type as they reach the provider when ``source`` is to be changed."""
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = BytesParser(policy=HTTP).parsebytes(
            b"Content-Type: "
            + request.headers["Content-Type"].encode()
            + b"\r\n\r\n"
            + request.read()
        )
        sent.extend(part for part in form.iter_parts() if part.get_filename())
        image = base64.b64encode(_png_bytes(size=(32, 32))).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": image}]})

    generate_images(
        root=tmp_path,
        cfg=_enabled_config(**settings),
        fallback_api_key="fixture-only",
        prompt="κάν' το μπλε",
        output_path="μπλε.png",
        source_image=source,
        transport=httpx.MockTransport(handler),
    )
    (picture,) = sent
    return picture.get_payload(decode=True), picture.get_content_type()


def _photo(size: tuple[int, int]) -> Image.Image:
    """Red on its left half, green on its right."""
    photo = Image.new("RGB", size, (200, 30, 30))
    photo.paste((30, 200, 30), (size[0] // 2, 0, size[0], size[1]))
    return photo


def _written(picture: Image.Image, kind: str, **options) -> bytes:
    out = io.BytesIO()
    picture.save(out, kind, **options)
    return out.getvalue()


def _shown(picture: bytes) -> tuple:
    """What a person sees of it: its size, its colours and every point."""
    with Image.open(io.BytesIO(picture)) as opened:
        opened.load()
        return opened.size, opened.mode, opened.info.get("icc_profile"), opened.tobytes()


_PLACE = '<x:xmpmeta exif:GPSLatitude="37,58.5N" photoshop:City="Αθήνα"/>'


def _with_place(picture: Image.Image, kind: str, **options) -> bytes:
    """A photo that says where it was taken in every way its format has."""
    notes = Image.Exif()
    notes[0x010F] = "Κάμερα"
    notes.get_ifd(0x8825).update({1: "N", 2: (37.0, 58.0, 30.1234), 3: "E", 4: (23.0, 43.0, 41.5)})
    options |= {"exif": notes, "icc_profile": b"colours" * 40}
    if kind == "PNG":
        text = PngInfo()
        text.add_text("Comment", "37.9715 N", zip=True)
        text.add_itxt("XML:com.adobe.xmp", _PLACE)
        return _written(picture, kind, pnginfo=text, **options)
    if kind == "WEBP":
        return _written(picture, kind, xmp=_PLACE.encode(), **options)
    # A phone keeps a short clip behind the photo, which says the place once more.
    return (
        _written(picture, kind, xmp=_PLACE.encode(), comment="37.9715 N", **options)
        + b"ftyp37.9715"
    )


@pytest.mark.parametrize(
    ("kind", "mode", "options"),
    [
        ("JPEG", "RGB", {}),
        ("JPEG", "L", {"progressive": True}),
        ("JPEG", "CMYK", {"restart_marker_blocks": 1}),
        *(("PNG", mode, {}) for mode in ("RGB", "RGBA", "P")),
        *(("WEBP", mode, {"lossless": mode == "RGBA"}) for mode in ("RGB", "RGBA")),
    ],
)
def test_a_photo_doesnt_say_where_it_was_taken(
    tmp_path: Path, kind: str, mode: str, options: dict
) -> None:
    source = _with_place(_photo((65, 47)).convert(mode), kind, **options)
    with Image.open(io.BytesIO(source)) as picture:
        assert picture.getexif().get_ifd(0x8825)
    sent, media_type = _sent_to_change(tmp_path, source)
    assert (_shown(sent), media_type) == (_shown(source), f"image/{kind.lower()}")
    with Image.open(io.BytesIO(sent)) as picture:
        assert not dict(picture.getexif())
        assert not {"exif", "xmp", "comment", "Comment", "photoshop"} & set(picture.info)
    for said in (b"37.9715", b"GPSLatitude", b"Exif", "Κάμερα".encode()):
        assert said not in sent


def test_a_photo_cut_off_behind_its_first_lines_still_loses_its_notes(tmp_path: Path) -> None:
    whole = _with_place(_photo((64, 48)), "JPEG")
    lines = whole.index(b"\xff\xda")
    assert without_notes(whole[: lines + 40]) is not None
    assert b"GPSLatitude" not in without_notes(whole[: lines + 40])
    # Parts that can't be told apart are said to be none, so the picture is drawn again instead.
    assert without_notes(whole[:30]) is None
    assert without_notes(_with_place(_photo((64, 48)), "PNG")[:-20]) is None
    assert without_notes(_with_place(_photo((64, 48)), "WEBP")[:60]) is None
    assert without_notes(b"RIFF\x04\0\0\0WEBP") is None
    assert without_notes("όχι εικόνα".encode()) is None


@pytest.mark.parametrize(
    "size",
    [(5712, 4284), (3840, 2160), (2160, 3840), (2600, 2600)],
    ids=["a phone's 24 megapixels", "a 4K screen", "4K upright", "square"],
)
def test_a_photo_larger_than_the_service_reads_is_sent_smaller(tmp_path: Path, size) -> None:
    # Sent as it was, a 4K photo ran the account's picture service out of memory, and nothing
    # was changed. No service draws a picture larger than it reads, at most 2048 on a side.
    sent, kind = _sent_to_change(tmp_path, _written(_photo(size), "JPEG"))
    with Image.open(io.BytesIO(sent)) as picture:
        width, height = picture.size
    assert kind == "image/jpeg"
    assert max(width, height) == 2048
    assert width / height == pytest.approx(size[0] / size[1], abs=0.002)


def test_a_16_bit_grey_scan_is_sent_smaller_with_its_greys(tmp_path: Path) -> None:
    # Scans and X-rays are often 16-bit grey. Drawn smaller, one came out plain white: turned
    # into colour, every value above 255 was cut to white, and the change of it was charged.
    scan = Image.new("I", (2600, 2000), 0)
    scan.paste(65535 // 2, (0, 0, 1300, 2000))
    scan.paste(65535 // 4, (1300, 0, 2600, 2000))
    source = _written(scan.convert("I;16"), "PNG")
    with Image.open(io.BytesIO(source)) as written:
        assert written.mode == "I;16" and written.convert("RGB").getpixel((100, 100)) == (255,) * 3
    sent, kind = _sent_to_change(tmp_path, source)
    with Image.open(io.BytesIO(sent)) as picture:
        assert (kind, max(picture.size)) == ("image/png", 2048)
        left, right = (
            picture.convert("L").getpixel((100, 100)),
            picture.convert("L").getpixel((1900, 100)),
        )
    assert abs(left - 127) <= 2 and abs(right - 63) <= 2


def test_a_photo_the_service_reads_whole_is_sent_as_it_is(tmp_path: Path) -> None:
    source = _written(_photo((2048, 1536)), "JPEG")
    assert _sent_to_change(tmp_path, source) == (source, "image/jpeg")


def test_a_phones_photo_with_a_second_picture_inside_is_sent_as_a_photo(tmp_path: Path) -> None:
    photo = _photo((64, 48))
    source = _written(photo, "MPO", save_all=True, append_images=[photo.resize((16, 12))])
    assert source.startswith(b"\xff\xd8\xff")
    sent, kind = _sent_to_change(tmp_path, source)
    with Image.open(io.BytesIO(sent)) as picture:
        assert (picture.format, picture.size) == ("JPEG", (64, 48))
    assert kind == "image/jpeg"


def test_a_photo_taken_upright_is_sent_upright(tmp_path: Path) -> None:
    # A phone writes the picture lying on its side, with a note on how to turn it.
    turned = Image.Exif()
    turned[0x0112] = 6
    sent, _ = _sent_to_change(tmp_path, _written(_photo((64, 48)), "JPEG", exif=turned))
    with Image.open(io.BytesIO(sent)) as picture:
        assert picture.size == (48, 64)
        assert picture.getexif().get(0x0112, 1) == 1
        top, bottom = picture.getpixel((24, 4)), picture.getpixel((24, 60))
    assert top[0] > top[1] and bottom[1] > bottom[0]


def test_a_gif_is_sent_as_its_first_picture_and_keeps_what_shows_through(tmp_path: Path) -> None:
    first = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
    first.paste((200, 30, 30, 255), (0, 0, 20, 20))
    sent, kind = _sent_to_change(
        tmp_path, _written(first, "GIF", save_all=True, append_images=[_photo((40, 20))])
    )
    with Image.open(io.BytesIO(sent)) as picture:
        assert (picture.format, picture.size) == ("PNG", (40, 20))
        assert picture.getpixel((5, 5))[0] > 150 and picture.getpixel((35, 5))[3] == 0
    assert kind == "image/png"


def test_a_picture_the_service_takes_is_sent_as_it_is(tmp_path: Path) -> None:
    source = _written(_photo((64, 48)), "WEBP")
    assert _sent_to_change(tmp_path, source) == (source, "image/webp")


def test_a_photo_whose_notes_are_damaged_can_still_be_changed(tmp_path: Path) -> None:
    # Saved by a program that writes its own resolution beside notes it doesn't understand.
    damaged = {"exif": b"Exif\x00\x00no notes here", "dpi": (72, 72)}
    small = _written(_photo((64, 48)), "JPEG", **damaged)
    without = _written(_photo((64, 48)), "JPEG", dpi=(72, 72))
    assert _sent_to_change(tmp_path, small) == (without, "image/jpeg")
    (tmp_path / "μπλε.png").unlink()
    cut_off = _written(_photo((64, 48)), "WEBP", exif=b"Exif\x00\x00MM\x00*\x00")
    sent, kind = _sent_to_change(tmp_path, cut_off)
    assert (_shown(sent), kind) == (_shown(cut_off), "image/webp")
    (tmp_path / "μπλε.png").unlink()
    sent, _ = _sent_to_change(tmp_path, _written(_photo((5712, 4284)), "JPEG", **damaged))
    with Image.open(io.BytesIO(sent)) as picture:
        assert picture.size == (2048, 1536)


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_a_photo_on_its_side_is_turned_although_another_note_is_damaged(
    tmp_path: Path, kind: str
) -> None:
    notes = Image.Exif()
    notes[0x0112] = 6
    notes[0x011A] = 72.0
    # The resolution is said to be text here, as some programs leave it.
    damaged = notes.tobytes().replace(b"\x01\x1a\x00\x05", b"\x01\x1a\x00\x02")
    assert damaged != notes.tobytes()
    sent, _ = _sent_to_change(tmp_path, _written(_photo((64, 48)), kind, exif=damaged))
    with Image.open(io.BytesIO(sent)) as picture:
        assert picture.size == (48, 64) and picture.getexif().get(0x0112, 1) == 1
        top, bottom = (picture.convert("RGB").getpixel((24, y)) for y in (8, 56))
    assert top[0] > 150 > top[1] and bottom[1] > 150 > bottom[0]


def test_a_picture_that_is_almost_all_colour_profile_can_still_be_changed(tmp_path: Path) -> None:
    # The profile doesn't get smaller with the picture, so making the picture smaller never ended.
    turned = Image.Exif()
    turned[0x0112] = 6
    source = _written(
        _photo((8, 16)), "JPEG", exif=turned, icc_profile=os.urandom(60_000), optimize=True
    )
    sent, _ = _sent_to_change(tmp_path, source, max_image_bytes=len(source))
    with Image.open(io.BytesIO(sent)) as picture:
        assert picture.size == (16, 8) and "icc_profile" not in picture.info


def test_a_small_file_that_holds_a_giant_picture_is_refused_before_it_is_drawn(
    tmp_path: Path,
) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        checked = kind + data
        return struct.pack(">I", len(data)) + checked + struct.pack(">I", zlib.crc32(checked))

    header = struct.pack(">IIBBBBB", 13_000, 13_000, 8, 6, 0, 0, 0)
    giant = (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", b"") + chunk(b"IEND", b"")
    )
    with pytest.raises(ImageGenerationError, match="13000x13000, which is too large"):
        _sent_to_change(tmp_path, giant)


def test_a_drawing_that_is_no_picture_format_of_the_service_stays_refused(tmp_path: Path) -> None:
    with pytest.raises(ImageGenerationError, match="must be a PNG, JPEG or WebP"):
        _sent_to_change(tmp_path, _written(_photo((64, 48)), "EPS"))


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (
            429,
            {"error": {"message": "Quota exceeded.", "code": "Insufficient_Quota"}},
            "insufficient_quota",
        ),
        (402, {"error": {"message": "Out of credits.", "code": "plan credits"}}, None),
        (503, "<html>busy</html>", None),
    ],
)
def test_a_refusal_carries_the_status_and_the_providers_own_code(tmp_path, status, body, code):
    def handler(_request: httpx.Request) -> httpx.Response:
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    with pytest.raises(ImageGenerationError) as raised:
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(),
            fallback_api_key="fixture-only",
            prompt="Anything",
            output_path="refused.png",
            transport=httpx.MockTransport(handler),
        )
    assert raised.value.status_code == status
    assert raised.value.provider_error_code == code
    assert f"HTTP {status}" in str(raised.value)
    assert not (tmp_path / "refused.png").exists()


def test_provider_response_body_is_bounded_before_json_parsing() -> None:
    response = httpx.Response(
        200,
        content=b"12345",
        request=httpx.Request("POST", "https://images.example.test/v1/images/generations"),
    )

    with pytest.raises(ImageGenerationError, match="configured byte limit"):
        _bounded_response(response, max_bytes=4, label="Image provider response")


def test_image_generation_configuration_is_opt_in_and_validated() -> None:
    cfg = AppConfig()
    assert cfg.image_generation.enabled is False

    cfg = set_config_value(cfg, "image_generation.enabled", "true")
    cfg = set_config_value(cfg, "image_generation.model", "provider/image-v2")
    cfg = set_config_value(cfg, "image_generation.api_key_env", "IMAGE_PROVIDER_KEY")
    cfg = set_config_value(cfg, "image_generation.timeout_s", "240")
    cfg = set_config_value(cfg, "image_generation.max_images_per_call", "2")

    assert cfg.image_generation.enabled is True
    assert cfg.image_generation.model == "provider/image-v2"
    assert cfg.image_generation.api_key_env == "IMAGE_PROVIDER_KEY"
    assert cfg.image_generation.timeout_s == 240.0
    assert cfg.image_generation.max_images_per_call == 2

    with pytest.raises(ConfigError):
        set_config_value(cfg, "image_generation.api_key_env", "NOT VALID")
    with pytest.raises(ConfigError):
        set_config_value(cfg, "image_generation.timeout_s", "901")
    with pytest.raises(ConfigError):
        set_config_value(cfg, "image_generation.max_images_per_call", "5")
    with pytest.raises(ConfigError):
        set_config_value(cfg, "image_generation.max_pixels", "67108865")
    with pytest.raises(ConfigError):
        set_config_value(cfg, "image_generation.base_url", "https://user:secret@example.test/v1")


def _answering(seen: list[httpx.Request], raw: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(raw).decode()}]})

    return httpx.MockTransport(handler)


def test_a_compressed_answer_is_read_once_and_limited_after_decoding(tmp_path: Path) -> None:
    """A service may gzip a large answer (the Alysis account's picture service does)."""
    import gzip

    picture = base64.b64encode(_png_bytes()).decode()
    answer = json.dumps({"data": [{"b64_json": picture}]}).encode()

    def compressed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            content=gzip.compress(answer),
        )

    result = generate_images(
        root=tmp_path,
        cfg=_enabled_config(),
        fallback_api_key="sk-test",
        prompt="A lighthouse",
        output_path="compressed.png",
        transport=httpx.MockTransport(compressed),
    )
    with Image.open(tmp_path / "compressed.png") as made:
        assert made.size == (7, 5)
    assert result["images"]
    # The byte limit counts the decoded answer, so a small gzip cannot expand past it.
    bomb = gzip.compress(b'{"data": [{"b64_json": "' + b"A" * 3_000_000 + b'"}]}')
    with pytest.raises(ImageGenerationError, match="exceeds the configured byte limit"):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(max_image_bytes=1024),
            fallback_api_key="sk-test",
            prompt="A lighthouse",
            output_path="bomb.png",
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"Content-Encoding": "gzip"}, content=bomb
                )
            ),
        )


def _sent(request: httpx.Request) -> dict[str, str]:
    """The fields of a JSON (generation) or multipart (edit) request."""
    if request.headers["content-type"].startswith("application/json"):
        return json.loads(request.content)
    fields: dict[str, str] = {}
    for part in request.content.split(
        b"--" + request.headers["content-type"].split("=")[1].encode()
    ):
        head, _, body = part.partition(b"\r\n\r\n")
        if b'name="' in head and b"filename=" not in head:
            name = head.split(b'name="')[1].split(b'"')[0].decode()
            fields[name] = body.rstrip(b"\r\n").decode()
    return fields


@pytest.mark.parametrize(
    ("setting", "named", "sent"),
    [
        ("medium", None, "medium"),  # the person's setting when the request names none
        ("low", None, "low"),
        ("high", "low", "low"),  # a lower quality the person asked for in the chat
        ("medium", "medium", "medium"),
        # The setting is the highest: asked unprompted, models chose a higher one, and each
        # picture took more of the person's usage than they had set.
        ("medium", "max", "medium"),
        ("low", "high", "low"),
        ("auto", "high", "high"),  # no setting to hold to: the provider's own choice
        # Asked for, auto is no preference: the provider's own choice could go past the setting.
        ("medium", "auto", "medium"),
        ("auto", "auto", None),  # the person left it to the provider: nothing is sent
    ],
)
def test_the_request_goes_out_with_the_named_quality_or_the_persons_setting(
    tmp_path, setting, named, sent
) -> None:
    seen: list[httpx.Request] = []
    result = generate_images(
        root=tmp_path,
        cfg=_enabled_config(quality=setting),
        fallback_api_key="test-key",
        prompt="Ένα ήσυχο λιμάνι την αυγή, χωρίς κείμενο.",
        output_path="harbour.png",
        quality=named,
        transport=_answering(seen, _png_bytes()),
    )
    assert _sent(seen[0]).get("quality") == sent
    assert result["quality"] == (sent or "auto")
    # Held to the setting, the model knows why, so it can tell a person who asked for more.
    held = named not in (None, "auto") and sent != named
    assert ("Settings" in result.get("quality_note", "")) == held


def test_a_quality_the_connection_does_not_accept_is_refused_before_any_request(tmp_path) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(ImageGenerationError, match="quality must be one of: low, medium, high"):
        generate_images(
            root=tmp_path,
            cfg=_enabled_config(qualities=["low", "medium", "high"]),
            fallback_api_key="test-key",
            prompt="一张安静的海港照片",
            output_path="harbour.png",
            quality="max",
            transport=_answering(seen, _png_bytes()),
        )
    assert seen == []


@pytest.mark.parametrize("named", ["auto", " AUTO ", ""])
def test_auto_where_the_connection_takes_no_auto_is_the_persons_setting(tmp_path, named) -> None:
    # The tool offers auto, the provider's own choice. A connection that declares qualities
    # without it (the account's service) refused the picture; no preference is the setting.
    seen: list[httpx.Request] = []
    result = generate_images(
        root=tmp_path,
        cfg=_enabled_config(quality="low", qualities=["low", "medium", "high", "xhigh", "max"]),
        fallback_api_key="test-key",
        prompt="Ένα ήσυχο λιμάνι την αυγή",
        output_path="harbour.png",
        quality=named,
        transport=_answering(seen, _png_bytes()),
    )
    assert _sent(seen[0])["quality"] == "low" and result["quality"] == "low"


def test_a_setting_the_connection_does_not_accept_leaves_the_choice_to_the_provider(
    tmp_path,
) -> None:
    seen: list[httpx.Request] = []
    generate_images(
        root=tmp_path,
        cfg=_enabled_config(quality="max", qualities=["auto", "low", "high"]),
        fallback_api_key="test-key",
        prompt="A quiet harbour at dawn",
        output_path="harbour.png",
        transport=_answering(seen, _png_bytes()),
    )
    assert "quality" not in _sent(seen[0])


def test_edits_go_to_the_declared_edit_model_and_new_pictures_to_the_model(tmp_path) -> None:
    seen: list[httpx.Request] = []
    cfg = _enabled_config(model="maker-model", edit_model="editor-model")
    made = generate_images(
        root=tmp_path,
        cfg=cfg,
        fallback_api_key="test-key",
        prompt="A red bicycle",
        output_path="new.png",
        transport=_answering(seen, _png_bytes()),
    )
    changed = generate_images(
        root=tmp_path,
        cfg=cfg,
        fallback_api_key="test-key",
        prompt="Make the bicycle blue",
        output_path="changed.png",
        source_image=_png_bytes(),
        transport=_answering(seen, _png_bytes()),
    )
    assert [request.url.path for request in seen] == [
        "/v1/images/generations",
        "/v1/images/edits",
    ]
    assert _sent(seen[0])["model"] == "maker-model" and made["model"] == "maker-model"
    assert _sent(seen[1])["model"] == "editor-model" and changed["model"] == "editor-model"
    assert _sent(seen[1])["quality"] == "medium"

    # Without an edit model, the model changes pictures too.
    generate_images(
        root=tmp_path,
        cfg=_enabled_config(model="maker-model"),
        fallback_api_key="test-key",
        prompt="Make it green",
        output_path="green.png",
        source_image=_png_bytes(),
        transport=_answering(seen, _png_bytes()),
    )
    assert _sent(seen[2])["model"] == "maker-model"


def test_an_image_service_of_the_same_account_gets_only_the_connections_own_key(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("ALYSIS_IMAGE_API_KEY", "sk-another-providers-key")
    monkeypatch.setenv("IMAGE_PROVIDER_KEY", "sk-configured-key")
    seen: list[httpx.Request] = []
    cfg = _enabled_config(key_from="connection", api_key_env="IMAGE_PROVIDER_KEY")
    # An owl's request: the connection's key, never the other keys around.
    generate_images(
        root=tmp_path,
        cfg=cfg,
        fallback_api_key=None,
        prompt="A lighthouse",
        output_path="owl.png",
        connection=ImageEndpoint(base_url="https://gateway.example.test/v1", api_key="slk_owner"),
        transport=_answering(seen, _png_bytes()),
    )
    # A chat's request: its own key.
    generate_images(
        root=tmp_path,
        cfg=cfg,
        fallback_api_key="slk_chat",
        prompt="A lighthouse",
        output_path="chat.png",
        transport=_answering(seen, _png_bytes()),
    )
    assert [request.headers["authorization"] for request in seen] == [
        "Bearer slk_owner",
        "Bearer slk_chat",
    ]
    assert all(request.url.host == "images.example.test" for request in seen)
    with pytest.raises(ImageGenerationError, match="No image API key"):
        generate_images(
            root=tmp_path,
            cfg=cfg,
            fallback_api_key=None,
            prompt="A lighthouse",
            output_path="none.png",
            transport=_answering(seen, _png_bytes()),
        )


def test_the_accounts_image_service_gets_only_the_saved_account_key(tmp_path, monkeypatch) -> None:
    from alysis_code import alysis_cloud
    from alysis_code.config import save_persisted_profile_key

    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_IMAGE_API_KEY", "sk-another-providers-key")
    monkeypatch.setenv("IMAGE_PROVIDER_KEY", "sk-configured-key")
    seen: list[httpx.Request] = []
    cfg = _enabled_config(key_from="account", api_key_env="IMAGE_PROVIDER_KEY")
    with pytest.raises(ImageGenerationError, match="No image API key"):
        generate_images(
            root=tmp_path,
            cfg=cfg,
            fallback_api_key="sk-the-chats-own-provider",
            prompt="A lighthouse",
            output_path="signed-out.png",
            transport=_answering(seen, _png_bytes()),
        )
    assert seen == []
    save_persisted_profile_key(alysis_cloud.PROFILE_KEY, "slk_account")
    generate_images(
        root=tmp_path,
        cfg=cfg,
        fallback_api_key="sk-the-chats-own-provider",
        prompt="A lighthouse",
        output_path="account.png",
        connection=ImageEndpoint(base_url="https://models.example.test/v1", api_key="sk-owl"),
        transport=_answering(seen, _png_bytes()),
    )
    assert [request.headers["authorization"] for request in seen] == ["Bearer slk_account"]
    assert seen[0].url.host == "images.example.test"


def test_picture_quality_settings_are_validated() -> None:
    cfg = AppConfig()
    assert cfg.image_generation.quality == "medium"
    for quality in ("low", "medium", "high", "xhigh", "max", "auto", " MAX "):
        cfg = set_config_value(cfg, "image_generation.quality", quality)
        assert cfg.image_generation.quality == quality.strip().casefold()
    with pytest.raises(ConfigError, match="image_generation.quality must be one of"):
        set_config_value(cfg, "image_generation.quality", "ultra")
    cfg = set_config_value(cfg, "image_generation.edit_model", "editor-model")
    assert cfg.image_generation.edit_model == "editor-model"
    cfg = set_config_value(cfg, "image_generation.edit_model", "")
    assert cfg.image_generation.edit_model is None
    with pytest.raises(ValueError):
        AppConfig(image_generation={"qualities": []})
    with pytest.raises(ValueError):
        AppConfig(image_generation={"qualities": ["low", "ultra"]})
    assert AppConfig(
        image_generation={"qualities": ["Low", "low", "max"]}
    ).image_generation.qualities == (
        "low",
        "max",
    )
