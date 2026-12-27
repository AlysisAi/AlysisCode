"""Draw the README header: a night sky with one star for every GitHub star.

The scene is a finished picture without stars. This script adds them, so the header can
be redrawn whenever somebody stars the repository. A star keeps its place for good:
number 40 is drawn at the same spot whether there are 40 stars or 4,000. The newest one
is amber.

Usage, from the repository root:

    python3 scripts/brand/make_star_sky.py --stars 256 --out build/star-sky

Writes wide.webp and phone.webp (animated), and wide-still.webp and phone-still.webp for
people who prefer reduced motion. `.github/workflows/star-sky.yml` runs it and publishes
the files on the `star-sky` branch, which is where the README loads them from.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path

from PIL import Image, ImageDraw

ASSETS = Path(__file__).resolve().parents[2] / "docs" / "assets" / "brand" / "star-sky"
FRAMES = 48
FRAME_MS = 90
CURSOR_FRAMES = 6  # the terminal cursor is on, then off, for this many frames
BLINK_FRAMES = (31, 32)
FALL_FRAMES = 9  # the newest star falls into place during the first frames
MAX_STARS = 20_000
STAR_COLOURS = ((244, 236, 226), (223, 243, 234), (190, 226, 214), (255, 226, 178))
AMBER = (255, 160, 48)


def star_positions(mask: Image.Image, count: int) -> list[tuple[int, int]]:
    """Return the first ``count`` places in the sky. A longer list starts with a shorter one."""
    width, height = mask.size
    pixels = mask.load()
    rng = random.Random(20260508)
    gap = width / 62
    cell = gap
    grid: dict[tuple[int, int], list[tuple[int, int]]] = {}
    places: list[tuple[int, int]] = []
    misses = 0
    while len(places) < min(count, MAX_STARS):
        x, y = int(rng.random() * width), int(rng.random() * height)
        if not pixels[x, y]:
            continue
        column, row = int(x / cell), int(y / cell)
        near = (
            other
            for i in (-1, 0, 1)
            for j in (-1, 0, 1)
            for other in grid.get((column + i, row + j), ())
        )
        if any(math.hypot(x - a, y - b) < gap for a, b in near):
            misses += 1
            if misses > 60:  # the sky is getting full, so let stars sit closer together
                gap, misses = gap * 0.97, 0
            continue
        grid.setdefault((column, row), []).append((x, y))
        places.append((x, y))
        misses = 0
    return places


def _mix(under: tuple[int, ...], over: tuple[int, ...], amount: float) -> tuple[int, ...]:
    return tuple(round(a + (b - a) * amount) for a, b in zip(under, over, strict=True))


def _square(image: Image.Image, x: float, y: float, size: int, colour, amount: float) -> None:
    left, top = round(x - size / 2), round(y - size / 2)
    if not (0 <= left < image.width and 0 <= top < image.height):
        return
    fill = _mix(image.getpixel((left, top)), colour, amount)
    ImageDraw.Draw(image).rectangle((left, top, left + size - 1, top + size - 1), fill=fill)


def _newest(image: Image.Image, x: float, y: float, unit: int, glow: float) -> None:
    step = unit + 2
    for reach, amount in ((4, 0.25), (3, 0.5), (2, 0.8), (1, 1.0)):
        for dx, dy in ((reach, 0), (-reach, 0), (0, reach), (0, -reach)):
            _square(image, x + dx * step, y + dy * step, step, AMBER, amount * glow)
    for dx, dy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
        _square(image, x + dx * step, y + dy * step, step, AMBER, 0.45 * glow)
    _square(image, x, y, step, (255, 226, 178), 1.0)


def draw(name: str, stars: int, out: Path) -> None:
    layout = json.loads((ASSETS / "layout.json").read_text(encoding="utf-8"))[name]
    scene = Image.open(ASSETS / f"{name}.webp").convert("RGB")
    mask = Image.open(ASSETS / f"{name}-sky.png").convert("1")
    patches = {
        part: (Image.open(ASSETS / f"{name}-{part}.webp").convert("RGB"), tuple(layout[part]))
        for part in ("cursor", "eyes")
    }
    unit = layout["unit"]
    places = star_positions(mask, stars)
    # A crowded sky gets quieter stars, so it stays a sky.
    calm = min(1.0, (1200 / max(1, len(places))) ** 0.35)

    night = scene.copy()
    twinkling = []
    for number, (x, y) in enumerate(places[:-1]):
        rng = random.Random(number)
        size = rng.choice((unit - 2, unit - 1, unit - 1, unit, unit + 1, unit + 2))
        colour = rng.choice(STAR_COLOURS)
        amount = (0.35 + 0.6 * rng.random()) * calm
        if rng.random() < 0.22:
            twinkling.append((x, y, size, colour, amount, rng.randrange(FRAMES)))
        else:
            _square(night, x, y, size, colour, amount)

    def frame(index: int, *, moving: bool = True) -> Image.Image:
        image = night.copy()
        for x, y, size, colour, amount, phase in twinkling:
            wave = 0.5 + 0.5 * math.cos(2 * math.pi * (index + phase) / FRAMES * 2)
            level = round((0.35 + 0.65 * wave) * 4) / 4  # few steps keep the file small
            _square(image, x, y, size, colour, amount * level)
        if moving and (index // CURSOR_FRAMES) % 2:
            image.paste(*patches["cursor"])
        if moving and index in BLINK_FRAMES:
            image.paste(*patches["eyes"])
        if places:
            # The newest star has rays. Near an edge it moves in a little until the next arrives.
            room = 5 * (unit + 2)
            x = min(max(places[-1][0], room), image.width - room)
            y = min(max(places[-1][1], room), image.height - room)
            if moving and index < FALL_FRAMES:
                for tail in range(9):
                    left = FALL_FRAMES - index + tail * 0.45
                    sx, sy = x + left * unit * 5, y - left * unit * 3.2
                    if sy > 0:
                        _square(
                            image, sx, sy, max(3, unit + 2 - tail // 2), AMBER, 0.95 - tail * 0.1
                        )
            else:
                since = index - FALL_FRAMES
                pulse = 0.75 + 0.25 * math.cos(since / 5) if moving else 1.0
                _newest(image, x, y, unit, pulse)
        return image

    out.mkdir(parents=True, exist_ok=True)
    frames = [frame(index) for index in range(FRAMES)]
    frames[0].save(
        out / f"{name}.webp",
        save_all=True,
        append_images=frames[1:],
        duration=FRAME_MS,
        loop=0,
        quality=84,
        method=4,
        kmin=FRAMES,
        kmax=FRAMES + 1,
    )
    frame(0, moving=False).save(out / f"{name}-still.webp", quality=88, method=6)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stars", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    arguments = parser.parse_args()
    if arguments.stars < 0:
        parser.error("--stars cannot be negative")
    for name in ("wide", "phone"):
        draw(name, arguments.stars, arguments.out)


if __name__ == "__main__":
    main()
