"""Compose the marketplace preview from real HiDPI Omabox captures via Dolly.

Usage: python3 -I tools/preview/compose.py preview.png
Inputs (beside this file): bar-play-1.png and bar-name.png, native @4x Omabox
captures of the bar item (stock Omarchy, Tokyo Night, playing Late Night),
rendered through Dolly using dolly-play.json and dolly-name.json.
The card shows only the middle band (about y 214-686 of 900); the detail page
shows all of it.
"""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
W, H = 1600, 900
BG = (17, 18, 26)
FG = (192, 202, 245)
TEXT = (169, 177, 214)
MUTED = (120, 128, 170)
ACCENT = (122, 162, 247)   # the comb's own highlight
LINE = (41, 46, 66)

FONT = "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-{}.ttf"


def font(style, size):
    return ImageFont.truetype(FONT.format(style), size)


def render_dolly_card(src_name, stage_name, size):
    """Render a native @4x bar capture through Dolly at 2x supersampling."""
    src_path = HERE / src_name
    stage_path = HERE / stage_name
    tw, th = size
    dolly_bin = shutil.which("dolly")
    if dolly_bin and stage_path.is_file():
        with tempfile.TemporaryDirectory(prefix="mood-dolly-") as tmp:
            tdir = Path(tmp)
            (tdir / "frames").mkdir()
            (tdir / "out").mkdir()
            shutil.copy2(src_path, tdir / "frames/source.png")
            shutil.copy2(stage_path, tdir / "stage.json")
            out_png = tdir / "out/render.png"
            subprocess.run(
                [
                    dolly_bin, "render", str(tdir),
                    "--size", f"{tw * 2}x{th * 2}",
                    "--still", "0.0",
                    "--taps", "128",
                    "--out", str(out_png),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return Image.open(out_png).convert("RGB").resize((tw, th), Image.LANCZOS)

    # Fallback if dolly is unavailable: crisp Lanczos fit of the native @4x capture.
    return Image.open(src_path).convert("RGB").resize((tw, th), Image.LANCZOS)


def paste_framed(canvas, draw, card, at, radius=10):
    """Paste a rounded studio card with a crisp Tokyo Night hairline border."""
    x, y = at
    cw, ch = card.size
    mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, cw - 1, ch - 1], radius=radius, fill=255)
    canvas.paste(card, (x, y), mask)
    draw.rounded_rectangle([x, y, x + cw - 1, y + ch - 1], radius=radius, outline=LINE, width=1)


def main():
    out_path = Path(sys.argv[1])
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # ---- hero band (what the card keeps: y 214..686) -------------------------
    BAND_TOP, BAND_BOTTOM = 250, 650
    mid = (BAND_TOP + BAND_BOTTOM) // 2

    title = font("Bold", 168)
    tag = font("Regular", 40)
    x0 = 104
    d.text((x0, mid - 30), "mood", font=title, fill=FG, anchor="ls")
    d.text((x0 + 6, mid + 50), "Background music", font=tag, fill=TEXT, anchor="ls")
    d.text((x0 + 6, mid + 104), "that lives in your bar.", font=tag, fill=TEXT, anchor="ls")

    # 3D macro hero shot of the playing comb on the real Omarchy bar
    cw, ch = 760, 328
    play_card = render_dolly_card("bar-play-1.png", "dolly-play.json", (cw, ch))
    bx, by = W - 104 - cw, mid - ch // 2 - 4
    paste_framed(img, d, play_card, (bx, by), radius=12)

    # ---- above the band (detail page only) ----------------------------------
    small = font("Regular", 22)
    d.text((x0, 114), "an Omarchy bar plugin", font=small, fill=MUTED, anchor="ls")
    nw, nh = 450, 144
    name_card = render_dolly_card("bar-name.png", "dolly-name.json", (nw, nh))
    nx, ny = W - 104 - nw, 46
    paste_framed(img, d, name_card, (nx, ny), radius=10)
    d.text((nx - 24, ny + nh // 2 + 8), "scroll sideways to change the mood",
           font=small, fill=MUTED, anchor="rs")

    # ---- below the band (detail page only) ----------------------------------
    catalog = HERE.parents[1] / "catalog"
    names = json.loads((catalog / "categories.json").read_text())
    moods = [names["names"][key] for key in names["order"]]
    tracks = json.loads((catalog / "catalog.json").read_text())["tracks"]
    f = font("Regular", 24)
    y = 738
    d.line([(x0, y - 34), (W - 104, y - 34)], fill=LINE, width=1)
    x = x0
    for m in moods:
        w = d.textlength(m, font=f)
        if x + w > W - 104:
            x, y = x0, y + 42
        d.text((x, y), m, font=f, fill=ACCENT if m == "Late Night" else TEXT, anchor="ls")
        x += w + 26
    d.text((x0, y + 58), f"{len(moods)} moods  ·  {len(tracks)} free CC0 tracks  ·  click to play, scroll to skip",
           font=small, fill=MUTED, anchor="ls")

    img.save(out_path, optimize=True)


if __name__ == "__main__":
    main()
