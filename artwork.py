"""Covers for podcasts whose source has no artwork: the title on a color of its own."""

import colorsys
import hashlib
import io
from urllib.parse import quote

from PIL import Image, ImageDraw, ImageFont

PIXELS = 1400
MARGIN = 120


def cover_url(server, title):
    return f"{server}/artwork/{quote(title[:200], safe='')}.png"


def wrapped(title, font):
    """The title's words in lines that fit between the margins, or None if a word doesn't."""
    lines = [""]
    for word in title.split():
        line = f"{lines[-1]} {word}".strip()
        if font.getlength(line) <= PIXELS - 2 * MARGIN:
            lines[-1] = line
        elif font.getlength(word) <= PIXELS - 2 * MARGIN:
            lines.append(word)
        else:
            return None
    return lines


def cover(title):
    """A PNG with the title as large as fits."""
    hue = hashlib.sha1(title.encode()).digest()[0] / 256
    image = Image.new("RGB", (PIXELS, PIXELS), tuple(round(255 * c) for c in colorsys.hls_to_rgb(hue, 0.27, 0.55)))
    draw = ImageDraw.Draw(image)
    for size in range(260, 20, -10):
        font = ImageFont.load_default(size)
        lines = wrapped(title, font)
        if lines and len(lines) * size * 1.2 <= PIXELS - 2 * MARGIN:
            break
    draw.multiline_text((MARGIN, PIXELS / 2), "\n".join(lines or [title]), font=font, fill="white", anchor="lm", spacing=size * 0.2)
    png = io.BytesIO()
    image.save(png, "PNG")
    return png.getvalue()
