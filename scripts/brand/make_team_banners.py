"""Alysis team-of-owls banners, drawn in square pixels like make_brand_svgs.py.

No fonts: every letter is a 5x7 pixel glyph, so text stays crisp in any renderer.

Usage, from the repository root:

    python3 scripts/brand/make_team_banners.py docs/assets/brand

Writes the files the README and social preview use: alysis-banner-light.svg,
alysis-banner-dark.svg, og-image-1200x630.svg, owl-cast.svg, and
x-banner-1500x500.svg. Render a PNG with cairosvg or rsvg-convert when a raster
file is needed. GitHub's social preview uses og-image-1200x630.png.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

OWL = """\
.####.........####...
..###.........###....
...#############.....
...#############.....
...##############....
..##ooo#####ooo###...
..##ooooo##oooooo#...
..##o##oo##o##ooo#...
.###o##ooooo##ooo#...
.##ooooooooooooo##...
.##ooooo###ooo#####..
.##ooooo###o#######..
###oooooo#oo########.
##oooooooooo########.
##oooooooooo#########
##oooooooooo#########
###ooooooooo#########
.##ooooooooo#########
.##oooooooooo#######.
.###ooooooooo#######.
..################...""".splitlines()


# Split ink cells into body (reachable from outside) and features (eyes, beak).
def _classify():
    H, W = len(OWL), len(OWL[0])
    seen, stack = set(), []
    for y in range(H):
        for x in range(W):
            if (x in (0, W - 1) or y in (0, H - 1)) and OWL[y][x] != "o":
                stack.append((x, y))
    while stack:
        x, y = stack.pop()
        if (x, y) in seen or not (0 <= x < W and 0 <= y < H) or OWL[y][x] == "o":
            continue
        seen.add((x, y))
        stack += [(x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)]
    body, eyes, beak, face = [], [], [], []
    for y in range(H):
        for x in range(W):
            c = OWL[y][x]
            if c == "o":
                face.append((x, y))
            elif c == "#":
                if (x, y) in seen:
                    body.append((x, y))
                elif y < 10:
                    eyes.append((x, y))
                else:
                    beak.append((x, y))
    occupied = set(body + eyes + beak + face)
    outline = sorted(
        {(x + dx, y + dy) for x, y in occupied for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))}
        - occupied
    )
    return body, eyes, beak, face, outline


BODY, EYES, BEAK, FACE, OUTLINE = _classify()

FONT = {
    "A": [".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "B": ["####.", "#...#", "#...#", "####.", "#...#", "#...#", "####."],
    "C": [".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."],
    "D": ["####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."],
    "E": ["#####", "#....", "#....", "####.", "#....", "#....", "#####"],
    "F": ["#####", "#....", "#....", "####.", "#....", "#....", "#...."],
    "G": [".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".###."],
    "H": ["#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"],
    "I": [".###.", "..#..", "..#..", "..#..", "..#..", "..#..", ".###."],
    "K": ["#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"],
    "L": ["#....", "#....", "#....", "#....", "#....", "#....", "#####"],
    "M": ["#...#", "##.##", "#.#.#", "#.#.#", "#...#", "#...#", "#...#"],
    "N": ["#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"],
    "O": [".###.", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "P": ["####.", "#...#", "#...#", "####.", "#....", "#....", "#...."],
    "Q": [".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"],
    "R": ["####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"],
    "S": [".####", "#....", "#....", ".###.", "....#", "....#", "####."],
    "T": ["#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."],
    "U": ["#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."],
    "V": ["#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."],
    "W": ["#...#", "#...#", "#...#", "#.#.#", "#.#.#", "##.##", "#...#"],
    "Y": ["#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."],
    ".": [".", ".", ".", ".", ".", ".", "#"],
    "$": ["..#..", ".####", "#.#..", ".###.", "..#.#", "####.", "..#.."],
    "1": ["..#..", ".##..", "..#..", "..#..", "..#..", "..#..", ".###."],
    " ": ["...", "...", "...", "...", "...", "...", "..."],
}


def cells_to_path(cells, x0, y0, size):
    rows = {}
    for cx, cy in cells:
        rows.setdefault(cy, []).append(cx)
    parts = []
    for cy in sorted(rows):
        xs = sorted(rows[cy])
        start = prev = xs[0]
        for cx in xs[1:] + [None]:
            if cx is not None and cx == prev + 1:
                prev = cx
                continue
            w = (prev - start + 1) * size
            parts.append(f"M{x0 + start * size:g} {y0 + cy * size:g}h{w:g}v{size:g}h{-w:g}z")
            if cx is not None:
                start = prev = cx
    return "".join(parts)


def text_cells(text):
    cells, cursor = [], 0
    for i, ch in enumerate(text):
        g = FONT[ch]
        for cy, row in enumerate(g):
            for cx, bit in enumerate(row):
                if bit == "#":
                    cells.append((cursor + cx, cy))
        cursor += len(g[0]) + (1 if i < len(text) - 1 else 0)
    return cells, cursor


def text_w(text, size):
    return text_cells(text)[1] * size


def text(t, x, y, size, fill):
    cells, w = text_cells(t)
    return f'<path fill="{fill}" d="{cells_to_path(cells, x, y, size)}"/>'


def wordmark(x, y, size, ink, accent):
    w = text_w("ALYSIS", size)
    return (
        text("ALYSIS", x, y, size, ink)
        + f'<rect x="{x + w + size:g}" y="{y + 6 * size:g}" width="{size:g}" height="{size:g}" fill="{accent}"/>',
        w + 2 * size,
    )


# The cast. Colors stay in the Alysis palette family.
CAST = {
    "ALY": {
        "body": "#0E0F0E",
        "face": "#FFFFFF",
        "eyes": "#0E0F0E",
        "beak": "#0E0F0E",
        "outline": None,
    },
    "BIT": {
        "body": "#0C8050",
        "face": "#FFFFFF",
        "eyes": "#0E0F0E",
        "beak": "#0E0F0E",
        "outline": None,
    },
    "QUILL": {
        "body": "#C97A2B",
        "face": "#FFFFFF",
        "eyes": "#0E0F0E",
        "beak": "#0E0F0E",
        "outline": None,
    },
    "LUNA": {
        "body": "#3A3E39",
        "face": "#E8E5DA",
        "eyes": "#3CCB7F",
        "beak": "#0E0F0E",
        "outline": None,
    },
}


def owl(name, x0, y0, size, dark=False):
    c = dict(CAST[name])
    if dark and name == "BIT":
        c["body"] = "#3CCB7F"
    if dark and name == "QUILL":
        c["body"] = "#E39A45"
    if dark and name == "LUNA":
        c["outline"] = "#E8E5DA"
    out = ""
    if c["outline"]:
        out += f'<path fill="{c["outline"]}" d="{cells_to_path(OUTLINE, x0, y0, size)}"/>'
    for part, cells in (("face", FACE), ("body", BODY), ("eyes", EYES), ("beak", BEAK)):
        out += f'<path fill="{c[part]}" d="{cells_to_path(cells, x0, y0, size)}"/>'
    return out


def moon(cx, cy, r, disc, bead, beads=48, bead_size=6):
    out = [f'<circle cx="{cx:g}" cy="{cy:g}" r="{r:g}" fill="{disc}"/>']
    ring = r + 16
    for i in range(beads):
        a = 2 * math.pi * i / beads
        out.append(
            f'<rect x="{cx + ring * math.cos(a) - bead_size / 2:.1f}" y="{cy + ring * math.sin(a) - bead_size / 2:.1f}" width="{bead_size:g}" height="{bead_size:g}" fill="{bead}"/>'
        )
    return f'<g shape-rendering="geometricPrecision">{"".join(out)}</g>'


def branch(x, y, w, size, fill):
    # a pixel branch: a long bar with a few twigs
    s = f'<rect x="{x}" y="{y}" width="{w}" height="{size * 2}" fill="{fill}"/>'
    for i, tx in enumerate(range(int(x + 30), int(x + w - 20), 140)):
        dy = -size if i % 2 else size * 2
        s += f'<rect x="{tx}" y="{y + dy}" width="{size * 3}" height="{size}" fill="{fill}"/>'
    return s


def stars(pts, fill):
    return "".join(
        f'<rect x="{x}" y="{y}" width="{s}" height="{s}" fill="{fill}" fill-opacity="{o}"/>'
        for x, y, s, o in pts
    )


ORDER = ["BIT", "ALY", "LUNA", "QUILL"]


def svg(W, H, label, body):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
        f'role="img" aria-label="{label}" shape-rendering="crispEdges"><title>{label}</title>{body}</svg>\n'
    )


def x_banner():
    W, H = 1500, 500
    bg, word, claim, accent, sand = "#111311", "#F2F0E8", "#BDBBB2", "#3CCB7F", "#CFCABB"
    b = f'<rect width="{W}" height="{H}" fill="{bg}"/>'
    b += stars(
        [
            (60, 50, 4, 0.8),
            (420, 40, 4, 0.5),
            (700, 70, 6, 0.8),
            (760, 300, 4, 0.5),
            (980, 40, 4, 0.6),
            (1440, 60, 6, 0.8),
            (1460, 300, 4, 0.5),
            (560, 330, 4, 0.4),
            (250, 60, 4, 0.5),
            (1300, 30, 4, 0.6),
        ],
        "#E9E6DA",
    )
    x0 = 110
    wm, _ = wordmark(x0, 62, 14, word, accent)
    b += wm
    b += text("A TEAM OF OWLS", x0, 186, 6, word)
    b += text("FOR ALL YOUR WORK.", x0, 240, 6, word)
    b += text("ANY AI MODEL. FROM $1.", x0, 300, 4, claim)
    size = 7
    ow = 21 * size
    gap = 18
    total = 4 * ow + 3 * gap
    ox = 1440 - total
    base = 372
    b += moon(ox + total / 2, 230, 170, "#E9E6DA", "#3A3E39", beads=56)
    b += branch(ox - 40, base, total + 70, size, "#6B6455")
    for i, n in enumerate(ORDER):
        x = ox + i * (ow + gap)
        b += owl(n, x, base - ow + size, size, dark=True)
        tw = text_w(n, 3)
        b += text(n, x + ow / 2 - tw / 2, base + 34, 3, sand)
    return svg(
        W,
        H,
        "Alysis: four pixel owls, Bit, Aly, Luna and Quill, on a branch under the moon, next to the words: A team of owls for all your work. Any AI model. From $1.",
        b,
    )


def _sky(dark):
    """Sunrise and moonlight share the same 400 by 112 pixel grid."""
    top, horizon, disc = (
        ("#0b1930", "#418c85", "#fff3c8") if dark else ("#9bdddb", "#fff2c7", "#ffb159")
    )
    sky = f"""
    <defs>
      <linearGradient id="sky" x2="0" y2="1">
        <stop stop-color="{top}"/>
        <stop offset=".8" stop-color="{horizon}"/>
      </linearGradient>
    </defs>
    <rect width="400" height="112" fill="url(#sky)"/>
    <g fill="{disc}">
      <circle cx="298" cy="50" r="44" opacity=".09"/>
      <circle cx="298" cy="50" r="38" opacity=".15"/>
      <circle cx="298" cy="50" r="32"/>
    </g>"""
    if dark:
        glints = [(9, 21), (58, 12), (111, 63), (189, 14), (218, 38), (253, 16), (360, 28)]
        sky += '<g fill="#fff6ca">'
        for x, y in glints:
            sky += f'<path d="M{x} {y}h2v-2h1v2h2v1h-2v2h-1v-2h-2z"/>'
        sky += """
          <path d="M15 52h1v1h-1zM31 9h1v1h-1zM50 63h1v1h-1zM78 20h1v1h-1z
            M90 8h1v1h-1zM105 16h1v1h-1zM145 19h1v1h-1zM168 10h1v1h-1z
            M201 26h1v1h-1zM212 8h1v1h-1zM213 59h1v1h-1zM238 33h1v1h-1z
            M265 7h1v1h-1zM259 43h1v1h-1zM329 10h1v1h-1zM344 38h1v1h-1z
            M370 8h1v1h-1zM385 24h1v1h-1zM393 52h1v1h-1z"/>
        </g>"""
    else:
        sky += """
        <path fill="#31685e" d="M214 32h3v2h2v-2h3v-1h3v1h-2v2h-3v2h-4v-2h-2z
          M227 24h3v1h1v-1h2v-1h2v2h-3v2h-3v-1h-2zM236 34h2v1h2v-1h2v1h-2v1h-2v-1h-2z"/>"""
    opacity = ".13" if dark else ".68"
    sky += f"""
    <path fill="#fffce1" opacity="{opacity}" d="M0 16h9v-3h12v3h5v2h14v2H0zM43 18h6v2h-6z
      M120 11h10V9h12V6h15v3h6v3h10v2h-53zM110 12h7v2h-7z
      M198 54h9v-2h13v-3h6v-3h17v3h8v3h19v2zM251 39h26v2h-26z
      M311 32h13v-3h16v-3h9v4h6v2h-4v2h-40zM354 46h13v-4h10v-4h8v-3h15v13h-46z
      M0 62h7v-2h12v3h15v2H0zM62 68h24v2H62z"/>"""
    return sky


def _athens(dark):
    """Layer the hills, the Acropolis and the rooftops behind the owls."""
    hills, rock, stone, wall, roof, window = (
        ("#346578", "#245363", "#f7cd8a", "#183c49", "#102736", "#ffd987")
        if dark
        else ("#92c4b5", "#55978c", "#fff0bc", "#337a71", "#164e4b", "#ffdb95")
    )
    columns = "".join(f"M{x} 73h2v7h-2z" for x in range(120, 157, 4))
    return f"""
    <path fill="{hills}" d="M0 67h12v3h10v3h7v3h16v4h12v3h18v-3h14v-3h11v-3h12v5h55v4h9v-3h12v-5h10v-4h9v-3h16v5h15v4h118v-9h15v-4h12v-3h17v51H0z"/>
    <path fill="{rock}" d="M0 79h27v4h17v4h23v4h18v-3h12v-3h9v-3h10V71h44v8h6v3h8v5h12v3h17v-2h28v-5h139v-4h30v33H0z"/>
    <path fill="{stone}" d="M116 70h5v-1h6v-2h7v-1h8v1h7v2h6v1h5v2h-44z
      M117 73h42v1h-42z{columns}M116 79h44v2h-44zM102 84h9v1h-9zM111 82h16v1h-16zM158 82h9v1h-9z"/>
    <path fill="{wall}" d="M0 84h19v4h8v-5h8v5h3v3h13v-2h9v4h11v3h15v-4h6v3h5v-5h14v4h11v-6h11v3h8v-6h12v3h11v6h6v-3h7v5h16v-7h10v4h5v-7h7v6h10v-3h28v2h120v-6h27v27H0z"/>
    <path fill="{roof}" d="M0 95h42v3h5v-3h8v3h6v5h16v-4h6v-2h7v6h11v-5h8v-2h5v4h10v3h13v-9h10v-3h4v3h6v2h5v4h10v-2h14v5h6v-5h23v-3h8v3h22v-3h53v-5h34v3h30v-9h38v28H0z"/>
    <path fill="{window}" d="M29 87h2v2h-2zM38 94h2v2h-2zM44 100h2v2h-2zM51 92h3v1h-3zM65 95h2v2h-2zM70 97h2v2h-2z
      M80 102h2v2h-2zM85 102h2v2h-2zM99 92h2v2h-2zM104 92h2v2h-2zM113 103h3v2h-3z
      M125 91h3v1h-3zM143 97h2v3h-2zM149 97h2v3h-2zM155 103h2v2h-2zM164 95h2v2h-2z
      M106 106h5v1h-5zM134 96h2v2h-2zM151 108h2v1h-2zM179 100h2v2h-2zM196 93h3v2h-3zM209 102h3v3h-3zM242 100h2v2h-2zM259 103h2v2h-2zM265 103h2v2h-2zM285 99h2v2h-2zM318 106h2v2h-2zM324 96h3v2h-3z"/>"""


def readme_banner(theme):
    dark = theme == "dark"
    ink, dot, shade, leaf = (
        ("#fff7dd", "#60e6ae", "#091928", "#28716b")
        if dark
        else ("#103f3b", "#098560", "#103e39", "#3b8c68")
    )
    scene = _sky(dark) + _athens(dark)
    scene += wordmark(24, 27, 4.5, ink, dot)[0]
    # The branch extends from the foreground tree on the right.
    scene += f"""
    <path fill="{shade}" d="M0 77h4v-9h3v-9h3v9h3v8h2v9h2v10h5v-8h2v-9h2v-5h2v5h2v9h2v8h3v6h5v4h18v4h15v3H0z
      M400 50h-4v10h-5v7h-5v4h-5v4h-8v4H210v4h8v2h15v4h4v-4h46v2h27v3h21v3h9v3h12v5h9v5h6v6h33z"/>
    <path fill="{leaf}" d="M207 78h162v2H207zM224 83h11v1h-11zM253 82h28v1h-28zM312 85h25v2h-25z
      M392 62h-5v-2h-5v-6h5v2h3v3h2zM393 54v-5h3v-4h4v6h-3v3zM373 80h7v-3h5v-3h3v5h-4v3h-11zM392 87h3v-5h5v11h-8z
      M210 78h-6v-3h-4v-5h8v3h2zM214 85h-5v3h-6v-5h3v-2h8zM219 76h-5v-6h-3v-5h6v3h2z
      M363 108h-7v-4h-8v-5h-8v-3h10v3h8v4h5zM30 112v-5h8v-3h-5v-5h9v6h4v4h7v3z"/>
    <path fill="{dot}" d="M204 72h3v2h-3zM211 83h-4v2h4zM344 98h5v2h-5zM383 54h4v2h-4zM389 72h3v3h-3zM34 99h5v2h-5z"/>"""
    for i, name in enumerate(ORDER):
        x = 225 + 37 * i
        scene += owl(name, x, 47, 1.5, dark=dark)
    label = "Alysis. Bit, Aly, Luna and Quill above the rooftops of Athens."
    return svg(1200, 336, label, f'<g transform="scale(3)">{scene}</g>')


def og_image():
    t = dict(
        bg="#F7F7F2",
        disc="#E8E5DA",
        bead="#CFCABB",
        word="#0E0F0E",
        claim="#3F423D",
        accent="#0C8050",
        twig="#B9B4A4",
    )
    W, H = 1200, 630
    b = f'<rect width="{W}" height="{H}" fill="{t["bg"]}"/>'
    wm, wmw = wordmark(0, 0, 10, t["word"], t["accent"])
    b += wordmark((W - wmw) / 2, 60, 10, t["word"], t["accent"])[0]
    size = 6
    ow = 21 * size
    gap = 20
    total = 4 * ow + 3 * gap
    ox = (W - total) / 2
    base = 380
    b += moon(W / 2, 282, 118, t["disc"], t["bead"], beads=48)
    b += branch(ox - 30, base, total + 60, size, t["twig"])
    for i, n in enumerate(ORDER):
        b += owl(n, ox + i * (ow + gap), base - ow + size, size)
    line = "A TEAM OF OWLS FOR ALL YOUR WORK."
    b += text(line, (W - text_w(line, 5)) / 2, 450, 5, t["word"])
    sub = "ANY AI MODEL. FROM $1."
    b += text(sub, (W - text_w(sub, 3)) / 2, 520, 3, t["claim"])
    return svg(W, H, "Alysis: a team of owls for all your work. Any AI model. From $1.", b)


def cast_sheet():
    W, H = 1200, 420
    b = f'<rect width="{W}" height="{H}" fill="#F7F7F2"/>'
    size = 10
    ow = 210
    gap = 70
    total = 4 * ow + 3 * gap
    ox = (W - total) / 2
    for i, n in enumerate(ORDER):
        x = ox + i * (ow + gap)
        b += owl(n, x, 50, size)
        b += text(n, x + ow / 2 - text_w(n, 5) / 2, 320, 5, "#0E0F0E")
    return svg(W, H, "The Alysis owl cast: Bit, Aly, Luna and Quill", b)


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "x-banner-1500x500.svg": x_banner(),
        "alysis-banner-light.svg": readme_banner("light"),
        "alysis-banner-dark.svg": readme_banner("dark"),
        "og-image-1200x630.svg": og_image(),
        "owl-cast.svg": cast_sheet(),
    }
    for name, contents in files.items():
        (out / name).write_text(contents, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
