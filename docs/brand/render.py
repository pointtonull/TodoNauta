#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.11"
# dependencies = ["pillow"]
# ///
"""Render the ❄️ logo (ADR-016) as a GitHub social preview image and an avatar.

    render.py [--out DIR] [--only NAME ...]

Writes, for each background, `avatar-BG.png` (500x500, the size GitHub suggests for an account avatar), `social-BG.png`
(1280x640, the social preview size: at least 640x320, under 1 MB) and `social-BG-name.png` (the same with the name under the
mark), plus `sheet.png` with all of them side by side. With no --out the files go to a temp folder, so candidates never land in
the repo; run again with `--out docs/brand --only social-dark-name` to keep the chosen one.

The glyph is Noto Emoji's flat ❄ (googlefonts/noto-emoji, 2D/svg/emoji_u2744.svg; the README puts the images under Apache-2.0),
the name is set in JetBrains Mono Bold (OFL-1.1). Both are fetched at a pinned commit, checked against a SHA-256 and cached in
~/.cache/todonauta/brand. Apple's emoji art is not used: it is Apple's, and its bitmaps stop at 160 px. The SVG is rasterised
by `rsvg-convert` (`brew install librsvg`). No custom artwork (ADR-016): the emoji on a solid colour, with room around it.
GitHub has no API for the social preview or an account avatar: the file is uploaded by hand in the web UI.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

NOTO = "99701e07d3d1fe1bdbcdb14964547f0fd592966f"
JETBRAINS = "cd5227bd1f61dff3bbd6c814ceaf7ffd95e947d9"  # tag v2.304
ASSETS = {
    "emoji_u2744.svg": (
        f"https://raw.githubusercontent.com/googlefonts/noto-emoji/{NOTO}/2D/svg/emoji_u2744.svg",
        "55c9ed52bd0ed4595b07ab0f0695b418256ebc963c214fc3d19efff58f44b419",
    ),
    "JetBrainsMono-Bold.ttf": (
        f"https://raw.githubusercontent.com/JetBrains/JetBrainsMono/{JETBRAINS}/fonts/ttf/JetBrainsMono-Bold.ttf",
        "5590990c82e097397517f275f430af4546e1c45cff408bde4255dad142479dcb",
    ),
}
CACHE = Path.home() / ".cache" / "todonauta" / "brand"

# name: (background, name colour). The flake is pale blue, so it needs a dark or mid background to stand out.
BACKGROUNDS = {
    "dark": ("#0b1d2e", "#f2f7fb"),
    "blue": ("#1d4e7a", "#f2f7fb"),
    "light": ("#eef5fa", "#0b1d2e"),
}
AVATAR = 500
SOCIAL = (1280, 640)
NAME = "TodoNauta"


def fetch(name: str) -> Path:
    """The pinned asset in the cache, downloaded and hash-checked on first use."""
    url, sha = ASSETS[name]
    path = CACHE / name
    if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
        CACHE.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != sha:
            sys.exit(f"{name}: the download from {url} does not match the pinned SHA-256")
        path.write_bytes(data)
    return path


def glyph() -> Image.Image:
    """The ❄ at 1024 px with a transparent background."""
    rsvg = shutil.which("rsvg-convert")
    if not rsvg:
        sys.exit("rsvg-convert not found: brew install librsvg")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "glyph.png"
        subprocess.run([rsvg, "-w", "1024", "-h", "1024", "-o", str(out), str(fetch("emoji_u2744.svg"))], check=True)
        return Image.open(out).convert("RGBA")


def avatar(flake: Image.Image, bg: str) -> Image.Image:
    """A square with the flake at 60% of the side: 20% around it keeps it inside a circular crop."""
    image = Image.new("RGB", (AVATAR, AVATAR), bg)
    side = round(AVATAR * 0.6)
    mark = flake.resize((side, side), Image.Resampling.LANCZOS)
    image.paste(mark, ((AVATAR - side) // 2, (AVATAR - side) // 2), mark)
    return image


def social(flake: Image.Image, bg: str, ink: str, name: bool) -> Image.Image:
    """The preview: the flake centred, or the flake over the name."""
    width, height = SOCIAL
    image = Image.new("RGB", SOCIAL, bg)
    side = 300 if name else 400
    mark = flake.resize((side, side), Image.Resampling.LANCZOS)
    if not name:
        image.paste(mark, ((width - side) // 2, (height - side) // 2), mark)
        return image
    font = ImageFont.truetype(str(fetch("JetBrainsMono-Bold.ttf")), 120)
    left, top, right, bottom = font.getbbox(NAME)
    gap = 30
    y = round((height - (side + gap + bottom - top)) / 2)
    image.paste(mark, ((width - side) // 2, y), mark)
    ImageDraw.Draw(image).text((round((width - (left + right)) / 2), round(y + side + gap - top)), NAME, font=font, fill=ink)
    return image


def sheet(images: dict[str, Image.Image]) -> Image.Image:
    """Every output on one canvas, each scaled to fit a 400 px cell, for a look at all of them."""
    cell = 400
    names = list(images)
    columns = 3
    rows = -(-len(names) // columns)
    canvas = Image.new("RGB", (columns * (cell + 20) + 20, rows * (cell + 20) + 20), "#808080")
    for index, name in enumerate(names):
        image = images[name].copy()
        image.thumbnail((cell, cell), Image.Resampling.LANCZOS)
        x = 20 + (index % columns) * (cell + 20) + (cell - image.width) // 2
        y = 20 + (index // columns) * (cell + 20) + (cell - image.height) // 2
        canvas.paste(image, (x, y))
    return canvas


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "tn-brand", help="folder for the PNGs")
    parser.add_argument("--only", nargs="+", metavar="NAME", help="render just these (file names without .png)")
    args = parser.parse_args()

    flake = glyph()
    images: dict[str, Image.Image] = {}
    for key, (bg, ink) in BACKGROUNDS.items():
        images[f"avatar-{key}"] = avatar(flake, bg)
        images[f"social-{key}"] = social(flake, bg, ink, name=False)
        images[f"social-{key}-name"] = social(flake, bg, ink, name=True)
    unknown = set(args.only or []) - set(images)
    if unknown:
        sys.exit(f"no such image: {', '.join(sorted(unknown))}; choose from {', '.join(images)}")

    args.out.mkdir(parents=True, exist_ok=True)
    for name, image in images.items():
        if args.only and name not in args.only:
            continue
        path = args.out / f"{name}.png"
        image.save(path, optimize=True)
        print(f"{path}  {image.width}x{image.height}  {path.stat().st_size / 1024:.0f} KB")
    if not args.only:
        path = args.out / "sheet.png"
        sheet(images).save(path)
        print(path)


if __name__ == "__main__":
    main()
