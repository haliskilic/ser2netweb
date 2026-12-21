"""website/assets/social.png, the landing page's social preview (og:image, 1200 x 630): the
icon, the name, one line and the dashboard screenshot. Run by hand after the screenshot or
the wording changes (needs Pillow and the DejaVu fonts; the build uses the committed file):

    python3 website/make_social.py
"""
from __future__ import annotations

import os

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = "/usr/share/fonts/truetype/dejavu"
W, H = 1200, 630
BG_TOP, BG_BOTTOM = (26, 32, 74), (13, 17, 23)


def main() -> None:
    card = Image.new("RGB", (W, H))
    draw = ImageDraw.Draw(card)
    for y in range(H):
        f = y / (H - 1)
        draw.line([(0, y), (W, y)], fill=tuple(round(a + (b - a) * f)
                                               for a, b in zip(BG_TOP, BG_BOTTOM, strict=True)))
    shot = Image.open(os.path.join(ROOT, "docs", "screenshots", "02-dashboard.png")).convert("RGB")
    shot = shot.resize((760, round(760 * shot.height / shot.width)), Image.LANCZOS)
    x, y = 520, 150
    shadow = Image.new("RGBA", (shot.width + 40, shot.height + 40), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle([20, 20, shot.width + 20, shot.height + 20],
                                     fill=(0, 0, 0, 170))
    card.paste(shadow.filter(ImageFilter.GaussianBlur(14)), (x - 20, y - 10), shadow.filter(
        ImageFilter.GaussianBlur(14)))
    card.paste(shot, (x, y))
    icon = Image.open(os.path.join(ROOT, "packaging", "assets", "ser2netweb.png")).convert("RGBA")
    icon = icon.resize((96, 96), Image.LANCZOS)
    card.paste(icon, (64, 64), icon)
    bold = ImageFont.truetype(os.path.join(FONTS, "DejaVuSans-Bold.ttf"), 64)
    regular = ImageFont.truetype(os.path.join(FONTS, "DejaVuSans.ttf"), 30)
    small = ImageFont.truetype(os.path.join(FONTS, "DejaVuSans.ttf"), 24)
    draw.text((180, 74), "ser2netweb", font=bold, fill=(255, 255, 255))
    lines = ["Serial ports on the", "network, managed", "from a web page."]
    for i, line in enumerate(lines):
        draw.text((64, 230 + i * 44), line, font=regular, fill=(235, 238, 245))
    for i, line in enumerate(["Web UI · REST API", "LAN cluster · CAN buses",
                              "Windows · Linux · macOS"]):
        draw.text((64, 400 + i * 36), line, font=small, fill=(160, 170, 200))
    draw.text((64, 560), "haliskilic.github.io/ser2netweb", font=small, fill=(121, 134, 203))
    out = os.path.join(ROOT, "website", "assets", "social.png")
    card.save(out, optimize=True)
    print(out)


if __name__ == "__main__":
    main()
