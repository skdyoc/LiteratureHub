"""One-off: draws literaturehub.ico next to this file.

    python packaging/make_icon.py        (needs Pillow: pip install pillow)

A flat open book on an indigo tile - shapes that stay readable at 16 px.
The .ico is committed, so this only has to run again when the design changes.
"""
from pathlib import Path

from PIL import Image, ImageDraw

SIZE = 256
TILE = (59, 91, 219, 255)          # indigo
PAGE = (255, 255, 255, 255)

img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((0, 0, SIZE - 1, SIZE - 1), radius=52, fill=TILE)

# two pages meeting at the spine (middle), both tilted the same way
spine = SIZE // 2
left = [(26, 62), (spine - 6, 82), (spine - 6, 186), (26, 166)]
right = [(SIZE - 26, 62), (spine + 6, 82), (spine + 6, 186), (SIZE - 26, 166)]
d.polygon(left, fill=PAGE)
d.polygon(right, fill=PAGE)

# three lines of text per page
for y in (96, 118, 140):
    d.line((46, y - 8, 108, y + 6), fill=TILE, width=9)
    d.line((148, y + 6, 210, y - 8), fill=TILE, width=9)

out = Path(__file__).with_name("literaturehub.ico")
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                     (64, 64), (128, 128), (256, 256)])
print(f"wrote {out}")
