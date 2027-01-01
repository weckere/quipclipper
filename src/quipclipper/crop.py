"""Where a crop sits in the picture (M20): an aspect ratio or a custom rectangle -> pixels.

A crop is written as a ratio (``9:16``: the largest box of that shape, placed by ``at``) or a
rectangle (``X,Y,W,H``). Every number but the ratio's is a percentage of the picture as it is
shown, so one crop means the same on any resolution and on a scaled-down preview. The web
app's crop box does the same arithmetic (``cropBox`` in ``web/frontend/app.js``).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# The ratios the web app offers; any other W:H works too.
CROP_RATIOS = ("9:16", "1:1", "4:5", "16:9")
_CENTER = (50.0, 50.0)
# The smallest side worth encoding, in pixels (H.264 works in blocks of 16).
_MIN_SIDE = 16
_RATIO = re.compile(r"(\d{1,4}):(\d{1,4})")


@dataclass(frozen=True)
class Crop:
    """A parsed crop: ``ratio`` placed by ``at``, or ``rect``."""

    ratio: tuple[int, int] | None = None
    # Where the box sits in the room it leaves, in percent: 0 left/top, 100 right/bottom.
    at: tuple[float, float] = _CENTER
    rect: tuple[float, float, float, float] | None = None

    def box(self, frame: tuple[int, int]) -> tuple[int, int, int, int]:
        """(x, y, width, height) in a picture of ``frame``'s size, all even: H.264's usual
        pixel format stores colour for two by two pixels. ValueError when it is too small."""
        fw, fh = frame
        if self.rect is not None:
            x, y, w, h = (side * p / 100 for side, p in zip((fw, fh, fw, fh), self.rect))
        else:
            rw, rh = self.ratio
            w = min(fw, fh * rw / rh)
            h = w * rh / rw
            x, y = (fw - w) * self.at[0] / 100, (fh - h) * self.at[1] / 100
        w, h = min(_even(w), fw // 2 * 2), min(_even(h), fh // 2 * 2)
        if min(w, h) < _MIN_SIDE:
            raise ValueError(f"The crop would be {w}x{h} pixels; {_MIN_SIDE} is the least a "
                             "side can have.")
        return min(_even(x), (fw - w) // 2 * 2), min(_even(y), (fh - h) // 2 * 2), w, h


def _even(v: float) -> int:
    """The nearest even number."""
    return 2 * math.floor(v / 2 + 0.5)


def _percents(text: str, count: int) -> tuple[float, ...] | None:
    """``count`` comma-separated numbers from 0 to 100, or None."""
    try:
        got = tuple(float(p) for p in text.split(","))
    except ValueError:
        return None
    return got if len(got) == count and all(0 <= p <= 100 for p in got) else None


def parse_crop(spec: str | None, at: str | None = None) -> Crop | None:
    """The crop ``spec`` and ``at`` ("X,Y", a ratio's place) describe; None without a spec.
    ValueError says what is wrong with them."""
    spec, at = (spec or "").strip(), (at or "").strip()
    if not spec:
        if at:
            raise ValueError("A crop position needs a crop ratio to place.")
        return None
    ratio = _RATIO.fullmatch(spec)
    if ratio and int(ratio[1]) and int(ratio[2]):
        place = _percents(at, 2) if at else _CENTER
        if place is None:
            raise ValueError(f"The crop position must be X,Y in percent (0 to 100), got {at!r}.")
        return Crop(ratio=(int(ratio[1]), int(ratio[2])), at=place)
    rect = _percents(spec, 4)
    if rect is None or not rect[2] or not rect[3]:
        raise ValueError("The crop must be a ratio such as 9:16, or a rectangle X,Y,W,H in "
                         f"percent of the picture, got {spec!r}.")
    if at:
        raise ValueError("A crop position goes with a ratio; a rectangle has its own.")
    # A hair over is rounding (three thirds), not a mistake.
    if rect[0] + rect[2] > 100.1 or rect[1] + rect[3] > 100.1:
        raise ValueError(f"The crop {spec} reaches outside the picture.")
    return Crop(rect=rect)


def crop_filters(crop: Crop, size: tuple[int, int],
                 square: bool) -> tuple[list[str], tuple[int, int]]:
    """The ffmpeg filters that cut ``crop`` out of a picture shown at ``size``, and the size
    they leave. Pixels that aren't ``square`` are made so first, so the crop has the shape
    asked for wherever it is played."""
    x, y, w, h = crop.box(size)
    first = [] if square else [f"scale={size[0]}:{size[1]}:flags=lanczos", "setsar=1"]
    return [*first, f"crop={w}:{h}:{x}:{y}"], (w, h)
