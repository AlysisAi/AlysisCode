from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from scripts.brand import make_star_sky


@pytest.mark.parametrize("name", ["wide", "phone"])
def test_a_star_keeps_its_place_when_more_arrive(name: str) -> None:
    mask = Image.open(make_star_sky.ASSETS / f"{name}-sky.png").convert("1")

    few = make_star_sky.star_positions(mask, 40)
    many = make_star_sky.star_positions(mask, 5000)

    assert len(few) == 40
    assert len(set(many)) == 5000
    assert many[:40] == few
    assert all(mask.getpixel(place) for place in many)


@pytest.mark.parametrize("stars", [0, 1, 256])
def test_draws_both_headers(stars: int, tmp_path: Path) -> None:
    for name in ("wide", "phone"):
        make_star_sky.draw(name, stars, tmp_path)
        scene = Image.open(make_star_sky.ASSETS / f"{name}.webp")
        with Image.open(tmp_path / f"{name}.webp") as header:
            assert header.size == scene.size
            assert header.n_frames > 1
        with Image.open(tmp_path / f"{name}-still.webp") as still:
            assert still.size == scene.size
        assert (tmp_path / f"{name}.webp").stat().st_size < 5 * 1024 * 1024
