"""Podman logo: a little green alien riding in a glass-domed space pod.

Drawn procedurally (standard library only) and written as PNG and Windows .ico files:

    python pm_logo.py            regenerate assets/podman-*.png and assets/podman.ico

The app loads the files from assets/ and falls back to drawing at runtime if they're missing.
"""
from __future__ import annotations

import math
import os
import struct
import zlib

ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def _hex(c, a=1.0):
    c = c.lstrip("#")
    return (int(c[0:2], 16) / 255, int(c[2:4], 16) / 255, int(c[4:6], 16) / 255, a)


# ---- shapes in unit coordinates (0..1, y down). Each: (bbox, inside(x, y) -> bool)
def ellipse(cx, cy, rx, ry, rot=0.0, clip_y=None):
    c, s = math.cos(-rot), math.sin(-rot)
    r = max(rx, ry)

    def inside(x, y):
        if clip_y is not None and y > clip_y:
            return False
        dx, dy = x - cx, y - cy
        u, v = dx * c - dy * s, dx * s + dy * c
        return (u / rx) ** 2 + (v / ry) ** 2 <= 1.0
    return (cx - r, cy - r, cx + r, cy + r), inside


def circle(cx, cy, r, clip_y=None):
    return ellipse(cx, cy, r, r, clip_y=clip_y)


def segment(x1, y1, x2, y2, w):
    L2 = (x2 - x1) ** 2 + (y2 - y1) ** 2

    def inside(x, y):
        t = max(0.0, min(1.0, ((x - x1) * (x2 - x1) + (y - y1) * (y2 - y1)) / L2))
        px, py = x1 + t * (x2 - x1), y1 + t * (y2 - y1)
        return (x - px) ** 2 + (y - py) ** 2 <= (w / 2) ** 2
    return (min(x1, x2) - w, min(y1, y2) - w, max(x1, x2) + w, max(y1, y2) + w), inside


def ring_arc(cx, cy, r, w, a0, a1):
    """Thick arc (angles in degrees, 0 = right, counter-clockwise, y up)."""
    def inside(x, y):
        dx, dy = x - cx, cy - y
        d = math.hypot(dx, dy)
        if abs(d - r) > w / 2:
            return False
        a = math.degrees(math.atan2(dy, dx)) % 360
        return a0 <= a <= a1
    return (cx - r - w, cy - r - w, cx + r + w, cy + r + w), inside


INK = "#0f172a"      # outline color


def layers():
    """(shape, rgba) in paint order. Outlines are the same shape drawn slightly larger first."""
    L = []
    D = -0.06    # shift everything up so the picture is vertically centered

    def add(shape, color, a=1.0):
        L.append((shape, _hex(color, a)))

    o = 0.028   # outline width
    # thruster flame
    add(ellipse(0.5, 0.92 + D, 0.17, 0.07), "#f97316", 0.9)
    add(ellipse(0.5, 0.905 + D, 0.10, 0.04), "#fde047")
    # glass dome (back)
    add(circle(0.5, 0.58 + D, 0.36 + o, clip_y=0.70 + D), INK)
    add(circle(0.5, 0.58 + D, 0.36, clip_y=0.70 + D), "#bae6fd")
    # alien: antennae, body, head
    for sx in (-1, 1):
        add(segment(0.5 + sx * 0.06, 0.39 + D, 0.5 + sx * 0.12, 0.30 + D, 0.03 + o), INK)
        add(segment(0.5 + sx * 0.06, 0.39 + D, 0.5 + sx * 0.12, 0.30 + D, 0.03), "#22c55e")
        add(circle(0.5 + sx * 0.12, 0.295 + D, 0.042 + o * 0.8), INK)
        add(circle(0.5 + sx * 0.12, 0.295 + D, 0.042), "#bef264")
    add(ellipse(0.5, 0.66 + D, 0.14 + o, 0.08 + o), INK)
    add(ellipse(0.5, 0.66 + D, 0.14, 0.08), "#22c55e")
    add(ellipse(0.5, 0.475 + D, 0.185 + o, 0.15 + o), INK)
    add(ellipse(0.5, 0.475 + D, 0.185, 0.15), "#4ade80")
    add(ellipse(0.455, 0.415 + D, 0.07, 0.035, rot=-0.5), "#86efac")   # head shine
    for sx in (-1, 1):                                                  # big almond eyes
        add(ellipse(0.5 + sx * 0.08, 0.485 + D, 0.07, 0.042, rot=-sx * 0.55), INK)
        add(circle(0.5 + sx * 0.08 - 0.022, 0.488 + D, 0.014), "#ffffff")
    add(ring_arc(0.5, 0.535 + D, 0.04, 0.016, 200, 340), INK)          # little smile
    # glass glare (in front of the alien)
    add(ring_arc(0.5, 0.58 + D, 0.295, 0.035, 110, 150), "#ffffff", 0.8)
    # hull
    add(ellipse(0.5, 0.76 + D, 0.47 + o, 0.14 + o), INK)
    add(ellipse(0.5, 0.76 + D, 0.47, 0.14), "#64748b")
    add(ellipse(0.5, 0.725 + D, 0.45, 0.09), "#94a3b8")
    add(ellipse(0.5, 0.705 + D, 0.36, 0.04), "#cbd5e1")
    for x in (0.17, 0.335, 0.5, 0.665, 0.83):                          # running lights
        y = 0.765 + D + 0.065 * math.sqrt(1 - ((x - 0.5) / 0.47) ** 2)  # follow the hull's curve
        add(circle(x, y, 0.03 + o * 0.6), INK)
        add(circle(x, y, 0.03), "#facc15")
    return L


def render(size: int, ss: int = 4) -> bytes:
    """RGBA bytes (size x size), supersampled ss x ss per pixel."""
    L = layers()
    # pixel-space bounding boxes for quick rejection
    boxes = [(b[0] * size - 1, b[1] * size - 1, b[2] * size + 1, b[3] * size + 1) for (b, _), _c in L]
    out = bytearray(size * size * 4)
    n = ss * ss
    offs = [((i + 0.5) / ss, (j + 0.5) / ss) for j in range(ss) for i in range(ss)]
    for py in range(size):
        active_row = [k for k, bx in enumerate(boxes) if bx[1] <= py + 1 and bx[3] >= py]
        for px in range(size):
            act = [k for k in active_row if boxes[k][0] <= px + 1 and boxes[k][2] >= px]
            if not act:
                continue
            ar = ag = ab = aa = 0.0
            for ox, oy in offs:
                x, y = (px + ox) / size, (py + oy) / size
                r = g = b = a = 0.0                   # premultiplied "over" compositing
                for k in act:
                    (_bb, inside), (cr, cg, cb, ca) = L[k]
                    if inside(x, y):
                        r = cr * ca + r * (1 - ca)
                        g = cg * ca + g * (1 - ca)
                        b = cb * ca + b * (1 - ca)
                        a = ca + a * (1 - ca)
                ar += r
                ag += g
                ab += b
                aa += a
            if aa:
                i = (py * size + px) * 4
                out[i] = min(255, round(ar / aa * 255))
                out[i + 1] = min(255, round(ag / aa * 255))
                out[i + 2] = min(255, round(ab / aa * 255))
                out[i + 3] = min(255, round(aa / n * 255))
    return bytes(out)


def png_bytes(size: int, rgba: bytes | None = None) -> bytes:
    rgba = rgba if rgba is not None else render(size)
    raw = b"".join(b"\x00" + rgba[y * size * 4:(y + 1) * size * 4] for y in range(size))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico_bytes(pngs: dict) -> bytes:
    """Windows .ico holding PNG images (supported since Windows Vista)."""
    sizes = sorted(pngs)
    head = struct.pack("<HHH", 0, 1, len(sizes))
    off = 6 + 16 * len(sizes)
    entries, data = b"", b""
    for s in sizes:
        d = pngs[s]
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(d), off + len(data))
        data += d
    return head + entries + data


def asset(name: str) -> str:
    return os.path.join(ASSETS, name)


def write_assets():
    os.makedirs(ASSETS, exist_ok=True)
    pngs = {s: png_bytes(s) for s in ICO_SIZES}
    for s, d in pngs.items():
        with open(asset(f"podman-{s}.png"), "wb") as fh:
            fh.write(d)
    with open(asset("podman.ico"), "wb") as fh:
        fh.write(ico_bytes(pngs))
    with open(asset("podman-512.png"), "wb") as fh:
        fh.write(png_bytes(512, render(512, ss=3)))
    return ASSETS


if __name__ == "__main__":
    print("wrote", write_assets())
