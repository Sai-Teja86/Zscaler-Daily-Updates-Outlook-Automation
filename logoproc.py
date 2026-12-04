"""Logo clean-up on upload: drop a plain background so the logo blends into the mail header."""

from __future__ import annotations

import io
import logging
from collections import deque

log = logging.getLogger("logoproc")


def process(data: bytes) -> tuple[bytes, str, bool]:
    """Return (png_bytes, 'image/png', is_dark). The border-connected background colour becomes transparent.
    is_dark: the visible logo is dark, so it needs a light header to be readable. Falls back to the original image."""
    try:
        from PIL import Image
    except ImportError:
        log.warning("Pillow missing: logo used as uploaded")
        return data, _mime(data), False
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    if im.width > 600:
        im = im.resize((600, max(1, round(im.height * 600 / im.width))), Image.LANCZOS)
    w, h = im.size
    px = im.load()
    corners = [px[0, 0], px[w - 1, 0], px[0, h - 1], px[w - 1, h - 1]]
    if sum(1 for c in corners if c[3] < 16) < 3:   # not already transparent: remove the background colour
        bg = max(set(corners), key=corners.count)
        lo, hi = 24, 80

        def dist(c):
            return max(abs(c[0] - bg[0]), abs(c[1] - bg[1]), abs(c[2] - bg[2]))

        seen = bytearray(w * h)
        q: deque = deque()
        for x in range(w):
            q.extend(((x, 0), (x, h - 1)))
        for y in range(h):
            q.extend(((0, y), (w - 1, y)))
        while q:
            x, y = q.popleft()
            if x < 0 or y < 0 or x >= w or y >= h or seen[y * w + x]:
                continue
            c = px[x, y]
            d = dist(c)
            if d > hi:
                continue
            seen[y * w + x] = 1
            a = 0 if d <= lo else int(255 * (d - lo) / (hi - lo))
            px[x, y] = (c[0], c[1], c[2], min(c[3], a))
            q.extend(((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)))
    vis = [(r, g, b) for r, g, b, a in im.getdata() if a > 128]
    lum = (sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in vis) / len(vis)) if vis else 255
    bbox = im.getbbox()
    if bbox:
        im = im.crop(bbox)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue(), "image/png", lum < 150


def _mime(data: bytes) -> str:
    if data[:3] == bytes([255, 216, 255]):
        return "image/jpeg"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF":
        return "image/webp"
    return "image/png"
