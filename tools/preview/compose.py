"""Compose the marketplace preview from real Omabox captures.

Usage: python3 -I tools/preview/compose.py preview.png
Inputs (beside this file): bar-play-1.png (8x) and bar-name.png (4x), real
Omabox captures of the bar item (stock Omarchy, tokyo-night, playing Late Night).
The card shows only the middle band (about y 214-686 of 900); the detail page shows all of it.
"""
import json
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
W, H = 1600, 900
BG = (17, 18, 26)          # a step darker than the bar so the bar strips read as bars
BAR = (26, 27, 38)         # the captured bar background
FG = (192, 202, 245)
TEXT = (169, 177, 214)
MUTED = (120, 128, 170)
ACCENT = (122, 162, 247)   # the comb's own highlight
LINE = (41, 46, 66)

FONT = "/usr/share/fonts/TTF/JetBrainsMonoNerdFont-{}.ttf"
def font(style, size):
    return ImageFont.truetype(FONT.format(style), size)

img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)

def bar_strip(src, box, at, scale=1):
    """Paste a capture crop as a bar strip with a hairline edge."""
    crop = Image.open(HERE / src).convert("RGB").crop(box)
    if scale != 1:
        crop = crop.resize((crop.width * scale, crop.height * scale), Image.NEAREST)
    x, y = at
    d.rectangle([x - 1, y - 1, x + crop.width, y + crop.height], outline=LINE)
    img.paste(crop, (x, y))
    return crop.size

# ---- hero band (what the card keeps) ------------------------------------
BAND_TOP, BAND_BOTTOM = 250, 650
mid = (BAND_TOP + BAND_BOTTOM) // 2

title = font("Bold", 168)
tag = font("Regular", 40)
x0 = 104
d.text((x0, mid - 30), "mood", font=title, fill=FG, anchor="ls")
d.text((x0 + 6, mid + 50), "Background music", font=tag, fill=TEXT, anchor="ls")
d.text((x0 + 6, mid + 104), "that lives in your bar.", font=tag, fill=TEXT, anchor="ls")

# The comb while playing, from the real bar at 8x: monitor icon + the item.
cw, ch = 1856 - 1176, 208
bx, by = W - 104 - cw, mid - ch // 2 - 6
bar_strip("bar-play-1.png", (1176, 0, 1856, 208), (bx, by))

# ---- above the band (detail page only) ----------------------------------
small = font("Regular", 22)
d.text((x0, 104), "an Omarchy bar plugin", font=small, fill=MUTED, anchor="ls")
nw = 1416 - 1000
bar_strip("bar-name.png", (1000, 0, 1416, 104), (W - 104 - nw, 64))
d.text((W - 104 - nw - 24, 124), "scroll sideways to change the mood", font=small, fill=MUTED, anchor="rs")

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

img.save(sys.argv[1], optimize=True)
