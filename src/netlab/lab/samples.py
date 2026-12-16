"""Files to send. They are made from a seed, so every run sends the same bytes."""

from __future__ import annotations

import math
import random
import struct
from pathlib import Path

PICTURE = "landscape.bmp"
WIDTH, HEIGHT = 240, 150

_SKY = ((24, 32, 58), (84, 82, 120), (214, 132, 108), (244, 196, 140))
_RIDGES = ((106, 92, 124), (74, 72, 104), (46, 54, 82), (24, 34, 54))


def picture() -> bytes:
    """An uncompressed bitmap, stored from the top down.

    Uncompressed, so the part that has arrived can be drawn while the rest is still
    on its way.
    """
    rng = random.Random("netlab")
    ridges = []
    for layer in range(len(_RIDGES)):
        waves = [
            (rng.uniform(8, 18) / (k + 1), rng.uniform(0.6, 1.5) * (k + 1), rng.random() * 7)
            for k in range(5)
        ]
        base = HEIGHT * (0.52 + 0.12 * layer)
        ridges.append(
            [
                base + sum(a * math.sin(f * x / WIDTH * 2 * math.pi + p) for a, f, p in waves)
                for x in range(WIDTH)
            ]
        )
    pixels = bytearray()
    for y in range(HEIGHT):
        for x in range(WIDTH):
            color = _gradient(y / (HEIGHT * 0.72))
            sun = math.hypot(x - WIDTH * 0.68, y - HEIGHT * 0.43)
            if sun < 15:
                color = (255, 226, 178)
            elif sun < 60:
                glow = (1 - (sun - 15) / 45) ** 2 * 0.5
                color = _mix(color, (255, 210, 160), glow)
            for layer, ridge in enumerate(ridges):
                if y >= ridge[x]:
                    color = _mix(
                        _RIDGES[layer], (214, 132, 108), max(0, 0.22 - (y - ridge[x]) / 90)
                    )
            pixels += bytes(reversed(color))
    header = struct.pack("<2sIHHI", b"BM", 54 + len(pixels), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, WIDTH, -HEIGHT, 1, 24, 0, len(pixels), 2835, 2835, 0, 0)
    return header + info + bytes(pixels)


def _gradient(t: float) -> tuple[int, int, int]:
    t = min(max(t, 0.0), 0.999) * (len(_SKY) - 1)
    return _mix(_SKY[int(t)], _SKY[int(t) + 1], t % 1)


def _mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    red, green, blue = (round(x + (y - x) * t) for x, y in zip(a, b, strict=True))
    return red, green, blue


def noise(size: int, seed: int = 0) -> bytes:
    return random.Random(f"noise/{seed}").randbytes(size)


def prepare(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / PICTURE).write_bytes(picture())
