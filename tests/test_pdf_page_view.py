"""Looking at one page of a PDF with asset_view."""

from __future__ import annotations

import base64
import io
import sys

import pytest
from PIL import Image

from alysis_code.assets.local_tools import LocalAssetViewer
from alysis_code.config import AppConfig
from alysis_code.documents import pdf_program
from alysis_code.documents.__main__ import _render

pytest.importorskip("pypdfium2")
canvas_module = pytest.importorskip("reportlab.pdfgen.canvas")

VISION = "gpt-4o"


def _picture(viewer: LocalAssetViewer, result: dict) -> Image.Image:
    message = viewer.take_visual_message(result["visual_delivery_id"])
    url = message["content"][0]["image_url"]["url"]
    return Image.open(io.BytesIO(base64.b64decode(url.split(",")[1])))


@pytest.fixture
def viewer(tmp_path):
    canvas = canvas_module.Canvas(str(tmp_path / "Σάρωση.pdf"), pagesize=(600, 800))
    canvas.setFillColorRGB(1, 0, 0)
    canvas.rect(0, 0, 600, 800, fill=1, stroke=0)
    canvas.showPage()
    canvas.setFillColorRGB(0, 0, 1)
    canvas.rect(300, 400, 300, 400, fill=1, stroke=0)  # the top right quarter
    canvas.showPage()
    canvas.setPageSize((20000, 400))
    canvas.showPage()
    canvas.save()
    return LocalAssetViewer(root=tmp_path, cfg=AppConfig(model=VISION))


def test_a_page_is_seen_as_drawn_and_nothing_is_written(viewer, tmp_path):
    first = viewer.view({"path": "Σάρωση.pdf"})
    second = viewer.view({"path": "Σάρωση.pdf", "page": 2})
    assert first["page"] == 1 and second["reopen"] == {"path": "Σάρωση.pdf", "page": 2}
    assert second["source_dimensions"] == [1200, 1600]
    assert _picture(viewer, first).getpixel((600, 800)) == (255, 0, 0)
    picture = _picture(viewer, second)
    assert picture.getpixel((900, 400)) == (0, 0, 255)
    assert picture.getpixel((300, 400)) == (255, 255, 255)
    assert [path.name for path in tmp_path.iterdir()] == ["Σάρωση.pdf"]


def test_a_part_of_a_page_is_drawn_larger(viewer):
    crop = [500, 100, 700, 300]
    result = viewer.view({"path": "Σάρωση.pdf", "page": 2, "crop": crop})
    picture = _picture(viewer, result)
    assert result["source_dimensions"] == [1200, 1600] and picture.width == picture.height == 800
    # The quarter's edge is in the middle of the part.
    assert picture.getpixel((390, 400)) == (255, 255, 255)
    assert picture.getpixel((410, 400)) == (0, 0, 255)


def test_a_very_wide_page_fits(viewer):
    result = viewer.view({"path": "Σάρωση.pdf", "page": 3})
    assert result["source_dimensions"] == [1600, 32]


@pytest.mark.parametrize(
    ("arguments", "says"),
    [
        ({"page": 4}, "3 pages"),
        ({"page": 0}, "counted from 1"),
        ({"page": 2, "crop": [0, 0, 5000, 10]}, "1200 x 1600"),
        ({"path": "broken.pdf"}, "damaged"),
        ({"path": "photo.png", "page": 2}, "1 frames or pages"),
    ],
)
def test_what_can_not_be_shown_is_said(viewer, tmp_path, arguments, says):
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.7 nothing more")
    Image.new("RGB", (4, 4)).save(tmp_path / "photo.png")
    result = viewer.view({"path": "Σάρωση.pdf", **arguments})
    assert says in result["error"] and result["visual_delivered"] is False


_ENDLESS = (  # A pattern of steps so small that it is never filled.
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
    "/Resources << /Pattern << /P1 4 0 R >> >> /Contents 5 0 R >>",
    "<< /PatternType 1 /PaintType 1 /TilingType 1 /BBox [0 0 10 10] /XStep 0.001 "
    "/YStep 0.001 /Resources << >> /Length 19 >>\nstream\nq 0 0 10 10 re f Q\nendstream",
    "<< /Length 41 >>\nstream\nq /Pattern cs /P1 scn 0 0 200 200 re f Q\nendstream",
)


def test_a_page_that_never_stops_drawing_costs_only_this_look(viewer, tmp_path, monkeypatch):
    objects = "".join(f"{n} 0 obj\n{body}\nendobj\n" for n, body in enumerate(_ENDLESS, 1))
    (tmp_path / "in.pdf").write_text(f"%PDF-1.7\n{objects}trailer << /Size 6 /Root 1 0 R >>\n%%EOF")
    with monkeypatch.context() as patched:
        patched.setattr(pdf_program, "_DRAWING_SECONDS", -2)
        assert "Page 1 can't be drawn" in viewer.view({"path": "in.pdf"})["error"]
    assert viewer.view({"path": "Σάρωση.pdf"})["page"] == 1


def test_a_page_that_ends_the_pdf_library_is_named(tmp_path, monkeypatch):
    canvas = canvas_module.Canvas(str(tmp_path / "in.pdf"))
    for _ in range(3):
        canvas.showPage()
    canvas.save()
    (tmp_path / "shown").mkdir()
    # The library ends its whole program at the second page.
    code = """
import json, os, sys
pages = json.loads(sys.stdin.readline())["pages"]
open(pages[0]["output"], "wb").close()
os.abort()
"""
    monkeypatch.setattr(pdf_program, "engine_program", lambda *_: [sys.executable, "-c", code])
    with pytest.raises(ValueError, match="Page 2 can't be drawn"):
        _render(tmp_path / "in.pdf", tmp_path / "shown")
