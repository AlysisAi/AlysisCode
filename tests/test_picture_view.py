"""Looking closely at a picture with asset_view."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image, ImageDraw

from alysis_code.assets.local_tools import LocalAssetViewer
from alysis_code.config import AppConfig


@pytest.fixture
def viewer(tmp_path):
    return LocalAssetViewer(root=tmp_path, cfg=AppConfig(model="gpt-4o"))


def _picture(viewer: LocalAssetViewer, result: dict) -> Image.Image:
    message = viewer.take_visual_message(result["visual_delivery_id"])
    url = message["content"][0]["image_url"]["url"]
    return Image.open(io.BytesIO(base64.b64decode(url.split(",")[1])))


def test_a_part_of_a_very_large_photo_is_seen_in_full(viewer, tmp_path):
    photo = Image.new("L", (9000, 7000), "white")
    photo.putpixel((8000, 6000), 0)
    photo.save(tmp_path / "φωτο.png")

    result = viewer.view({"path": "φωτο.png", "crop": [7000, 5000, 9000, 7000]})

    assert result["source_dimensions"] == [9000, 7000]
    shown = _picture(viewer, result)
    assert shown.size == (2000, 2000)
    assert shown.getpixel((1000, 1000)) == (0, 0, 0)


@pytest.mark.parametrize("mode", ["RGBA", "LA", "P"])
def test_clear_parts_are_white_so_dark_ink_can_be_read(viewer, tmp_path, mode):
    ink = Image.new("RGBA", (100, 60), (0, 0, 0, 0))
    ImageDraw.Draw(ink).rectangle((20, 20, 40, 40), fill=(0, 0, 0, 255))
    ink.convert(mode).save(tmp_path / "signature.png")

    shown = _picture(viewer, viewer.view({"path": "signature.png"}))

    assert shown.getpixel((30, 30)) == (0, 0, 0)
    assert shown.getpixel((80, 50)) == (255, 255, 255)


def test_each_page_of_a_scan_and_frame_of_an_animation_can_be_seen(viewer, tmp_path):
    pages = [Image.new("RGB", (80, 60), colour) for colour in ("red", "lime", "blue")]
    for name in ("fax.tiff", "clip.gif", "clip.webp"):
        options = {"lossless": True} if name.endswith("webp") else {}
        pages[0].save(tmp_path / name, save_all=True, append_images=pages[1:], **options)

        result = viewer.view({"path": name, "page": 3})

        assert result["reopen"] == {"path": name, "page": 3}
        assert _picture(viewer, result).convert("RGB").getpixel((5, 5)) == (0, 0, 255)
        assert "3 frames or pages" in viewer.view({"path": name, "page": 4})["error"]


def test_a_picture_too_large_to_open_is_an_answer_not_a_crash(viewer, tmp_path, monkeypatch):
    Image.new("L", (300, 300)).save(tmp_path / "poster.png")
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)

    assert "too many pixels" in viewer.view({"path": "poster.png"})["error"]
