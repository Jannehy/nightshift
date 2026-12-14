"""Covers for the playlists Nightshift makes itself (Discover).

A playlist that arrives from an m3u8 gets a collage of its first album
covers from Navidrome - fine for a download, anonymous for a playlist that
has a name of its own. These are drawn instead: a field of two strong
colours with a row of discs in it, the playlist's name in white, Nightshift's
mark top right. Nothing but Pillow and numpy; the typeface is Inter (SIL Open
Font License, fonts/).
"""
import colorsys
import hashlib
import math
import os

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT = os.path.join(HERE, "fonts", "InterVariable.ttf")
SIDE = 1000
# Counted up when the drawing changes, so covers drawn before are redrawn.
DESIGN = 2


# ---------------------------------------------------------------- colour

def _rgb(h, s, v):
    return np.array(colorsys.hsv_to_rgb(h % 1.0, min(max(s, 0), 1), min(max(v, 0), 1)))


def palette(hue, second=None):
    """Five colours round a hue: the ground, three lights and a depth.
    `second` pulls two of them towards another hue - two-coloured covers."""
    other = hue + 0.13 if second is None else second
    return [
        _rgb(hue, 0.86, 0.60),           # ground
        _rgb(hue + 0.05, 0.78, 0.98),    # light, the hue's own
        _rgb(other, 0.82, 0.95),         # the neighbour
        _rgb(other + 0.06, 0.55, 1.00),  # a pale glow
        _rgb(hue - 0.05, 0.95, 0.30),    # depth
    ]


# Two hues each, strong and apart enough to be told at a glance; a cover
# takes one by number (the caller counts on) or by its name.
PALETTES = [
    (0.98, 0.07), (0.06, 0.93), (0.92, 0.78), (0.76, 0.62), (0.61, 0.50), (0.47, 0.36),
    (0.36, 0.52), (0.10, 0.99), (0.69, 0.88), (0.53, 0.74), (0.88, 0.05), (0.60, 0.40),
]


def pick(key):
    """A palette for a number (taken round the list) or a name."""
    if isinstance(key, int):
        return PALETTES[key % len(PALETTES)]
    return PALETTES[int(hashlib.sha256(str(key).encode()).hexdigest()[:8], 16) % len(PALETTES)]


def _smooth(edge0, edge1, x):
    t = np.clip((x - edge0) / (edge1 - edge0), 0, 1)
    return t * t * (3 - 2 * t)


def ground(colours, seed, side=SIDE, shape=None):
    """A field of soft lights: each colour a wide bell, mixed by weight.
    `shape` "moons" lays Nightshift's figure into it: discs behind one
    another, each a little lighter towards its rim."""
    rnd = np.random.default_rng(int(hashlib.sha256(str(seed).encode()).hexdigest()[:12], 16))
    y, x = np.mgrid[0:side, 0:side].astype(np.float32) / side
    turn = rnd.uniform(0, 2 * math.pi)
    spots = [  # where the lights stand before the cover's own turn, and how wide
        (0.50, 0.50, 0.90, 0.55),
        (0.16, 0.20, 0.42, 1.00),
        (0.90, 0.30, 0.40, 0.95),
        (0.62, 1.02, 0.36, 0.90),
        (0.02, 0.96, 0.40, 0.90),
    ]
    total = np.zeros((side, side), np.float32)
    mix = np.zeros((side, side, 3), np.float32)
    for (cx, cy, width, weight), colour in zip(spots, colours):
        if width < 0.9:
            dx, dy = cx - 0.5, cy - 0.5
            cx = 0.5 + dx * math.cos(turn) - dy * math.sin(turn) + rnd.uniform(-0.06, 0.06)
            cy = 0.5 + dx * math.sin(turn) + dy * math.cos(turn) + rnd.uniform(-0.06, 0.06)
            width *= rnd.uniform(0.9, 1.15)
        # stretched a little along a slant: lights that flow, not dots
        slant = rnd.uniform(0, math.pi)
        u = (x - cx) * math.cos(slant) + (y - cy) * math.sin(slant)
        v = -(x - cx) * math.sin(slant) + (y - cy) * math.cos(slant)
        w = weight * np.exp(-(u * u / (2 * (width * 1.25) ** 2) + v * v / (2 * (width * 0.8) ** 2)))
        total += w
        mix += w[..., None] * colour.astype(np.float32)
    field = mix / total[..., None]
    lum = float((field @ np.array([0.2126, 0.7152, 0.0722], np.float32)).mean())
    if lum > 0.42:                       # white letters have to stand on it
        field *= 0.42 / lum
    if shape == "moons":
        # discs behind one another, each a little lighter towards its rim
        k = rnd.uniform(-0.35, 0.35)
        for i in range(5):
            radius = 1.02 - i * 0.17
            cx = 0.5 + (0.30 + i * 0.045) * math.cos(0.9 + k) - 0.18
            cy = 0.5 + (0.30 + i * 0.045) * math.sin(0.9 + k) - 0.02
            d = np.hypot(x - cx, y - cy)
            inside = 1 - _smooth(radius - 0.004, radius + 0.004, d)
            lit = (0.10 + 0.05 * i) * _smooth(radius - 0.75, radius, d) - 0.05
            field = field * (1 + (inside * lit)[..., None])
    field += rnd.normal(0, 0.006, (side, side, 1)).astype(np.float32)   # grain against banding
    return Image.fromarray((np.clip(field, 0, 1) * 255).astype(np.uint8), "RGB")


# --------------------------------------------------------------- letters

def font(size, weight=600):
    f = ImageFont.truetype(FONT, int(round(size)))
    axes = [a["name"] if isinstance(a["name"], str) else a["name"].decode() for a in f.get_variation_axes()]
    values = []
    for a, spec in zip(axes, f.get_variation_axes()):
        if "eight" in a:
            values.append(weight)
        else:                                 # optical size: the display cut
            values.append(spec["maximum"])
    f.set_variation_by_axes(values)
    return f


def text_width(text, f, tracking=0.0):
    return sum(f.getlength(c) for c in text) + tracking * f.size * max(len(text) - 1, 0)


def put(draw, text, x, baseline, f, tracking=0.0, fill=(255, 255, 255, 255), ink=False):
    """Text standing on `baseline`, from x; `ink` begins at the first
    letter's ink instead of its side bearing."""
    if ink and text:
        x -= f.getbbox(text[0])[0]
    for c in text:
        draw.text((x, baseline), c, font=f, fill=fill, anchor="ls")
        x += f.getlength(c) + tracking * f.size
    return x


def wrap(text, f, room, tracking=0.0):
    lines, line = [], ""
    for word in text.split():
        trial = (line + " " + word).strip()
        if line and text_width(trial, f, tracking) > room:
            lines.append(line)
            line = word
        else:
            line = trial
    return lines + [line] if line else lines


# ----------------------------------------------------------------- marks

def mark_nightshift(height):
    """Nightshift's moon with its two notes (assets/mark.svg), white."""
    k = 4
    s = height * k / 100.0
    side = int(round(height * k))
    moon = Image.new("L", (side, side), 0)
    d = ImageDraw.Draw(moon)
    d.ellipse([(43.1374 - 30.4797) * s, (49.6279 - 30.4797) * s, (43.1374 + 30.4797) * s, (49.6279 + 30.4797) * s], fill=255)
    d.ellipse([(57.1073 - 29.2097) * s, (35.8697 - 29.2097) * s, (57.1073 + 29.2097) * s, (35.8697 + 29.2097) * s], fill=0)
    notes = Image.new("L", (side, side), 0)
    d = ImageDraw.Draw(notes)
    for cx, cy in ((61.0781, 46.1228), (79.1882, 41.4492)):
        head = Image.new("L", (side, side), 0)
        ImageDraw.Draw(head).ellipse([(cx - 6.6209) * s, (cy - 5.2578) * s, (cx + 6.6209) * s, (cy + 5.2578) * s], fill=255)
        head = head.rotate(18.335, center=(cx * s, cy * s), resample=Image.BICUBIC)
        notes = Image.fromarray(np.maximum(np.array(notes), np.array(head)))
    d = ImageDraw.Draw(notes)
    def line(x1, y1, x2, y2, w):
        d.line([x1 * s, y1 * s, x2 * s, y2 * s], fill=255, width=max(int(round(w * s)), 1))
        r = w * s / 2
        for px, py in ((x1, y1), (x2, y2)):
            d.ellipse([px * s - r, py * s - r, px * s + r, py * s + r], fill=255)
    line(66.3846, 46.1228, 66.628, 25.8707, 2.6289)
    line(84.4946, 41.4492, 84.738, 21.1971, 2.6289)
    line(66.628, 27.1851, 84.738, 22.5116, 5.2578)
    both = Image.fromarray(np.maximum(np.array(moon), np.array(notes)))
    box = both.getbbox()
    both = both.crop(box)
    return both.resize((max(int(round(both.width / k)), 1), max(int(round(both.height / k)), 1)), Image.LANCZOS)


def brand(img, side=SIDE):
    """The mark and the name, top right - where a playlist's maker stands."""
    name = "Nightshift"
    f = font(side * 0.052, 700)
    cap = side * 0.052 * 0.727                      # Inter's capitals
    height = cap * 1.95
    mark = mark_nightshift(height)
    gap = side * 0.012
    width = mark.width + gap + text_width(name, f, -0.02)
    right, top = side * (1 - 0.043), side * 0.036
    baseline = top + cap * 1.55
    x = right - width
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    white = Image.new("RGBA", mark.size, (255, 255, 255, 255))
    drop = cap * 1.50                               # the mark's top above the baseline
    layer.paste(white, (int(round(x)), int(round(baseline - drop))), mark)
    put(ImageDraw.Draw(layer), name, x + mark.width + gap, baseline, f, -0.02)
    return Image.alpha_composite(img.convert("RGBA"), layer).convert("RGB")


# ---------------------------------------------------------------- covers

def hue_of(text):
    return int(hashlib.sha256(text.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF


def titled(title, colours=None, shape="moons", side=SIDE):
    """The cover of a playlist called `title`: the name in the middle, as
    large as three lines allow. `colours` is a palette's number (the
    playlists of one listener counted on) or left to the name."""
    number = number_of(title if colours is None else colours)
    img = plain(number, side, shape).convert("RGBA")
    d = ImageDraw.Draw(img)
    room = side * 0.88
    # as large as three lines and the cover's width allow
    low, high = 0.05, 0.167
    for _ in range(12):
        size = (low + high) / 2
        f = font(side * size, 600)
        lines = wrap(title, f, room, -0.015)
        if len(lines) <= 3 and all(text_width(l, f, -0.015) <= room for l in lines):
            low = size
        else:
            high = size
    f = font(side * low, 600)
    lines = wrap(title, f, room, -0.015)
    pitch = f.size * 1.16
    cap = f.size * 0.727
    first = side * 0.53 - (pitch * (len(lines) - 1)) / 2 + cap / 2
    for i, l in enumerate(lines):
        put(d, l, (side - text_width(l, f, -0.015)) / 2, first + i * pitch, f, -0.015)
    return brand(img.convert("RGB"), side)


def number_of(key):
    """Which palette a number (taken round the list) or a name gets."""
    return PALETTES.index(pick(key))


def plain(number, side=SIDE, shape="moons"):
    """A palette's ground without a word on it. One picture for each of the
    twelve, whatever the playlist is called: a client that knows them can
    show the ground alone where the lettering would be cut - a page's
    backdrop - by telling which one a cover has from its colours."""
    number %= len(PALETTES)
    hue, second = PALETTES[number]
    return ground(palette(hue, second), "ground-%d" % number, side, shape)


def jpeg(title, colours=None, side=SIDE):
    """The cover as a JPEG, ready for Navidrome."""
    import io
    out = io.BytesIO()
    titled(title, colours, side=side).save(out, "JPEG", quality=90)
    return out.getvalue()
