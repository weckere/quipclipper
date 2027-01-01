"""How a re-encoded clip is made smaller (M20): an output resolution and a quality preset.

Neither touches a lossless cut. Without them the encoder's settings are what they have always
been, and that is also what ``original`` and ``balanced`` mean. What a choice comes to in
megabytes is :mod:`quipclipper.estimate`'s business.
"""

from __future__ import annotations

# What --resolution / `resolution` takes -> the box the picture is made to fit, turned on its
# side for a picture taller than it is wide.
RESOLUTIONS: dict[str, tuple[int, int] | None] = {
    "original": None, "1080p": (1920, 1080), "720p": (1280, 720)}
# What --quality / `quality` takes -> steps on the encoder's own scale (x264's CRF, VAAPI's
# QP), away from today's setting. Five steps halve or double the size, near enough.
QUALITIES = {"compact": 5, "balanced": 0, "sharp": -5}
# The settings `balanced` leaves alone: CRF 23 is x264's default, so it isn't spelled out.
X264_CRF = 23
VAAPI_QP = 24


def check_encode(resolution: str | None, quality: str | None) -> None:
    """ValueError when either isn't one of the names above (None is: as it has been)."""
    for name, value, known in (("resolution", resolution, RESOLUTIONS),
                               ("quality", quality, QUALITIES)):
        if value is not None and value not in known:
            raise ValueError(f"The {name} must be one of {', '.join(known)}, got {value!r}.")


def asks_encode(resolution: str | None, quality: str | None) -> bool:
    """Whether the options ask for anything a lossless copy can't give."""
    return bool(quality) or (resolution or "original") != "original"


def fit(frame: tuple[int, int], resolution: str | None) -> tuple[int, int] | None:
    """The even size that a picture shown at ``frame`` gets, or None when it stays as it is:
    it fits already (nothing is ever enlarged), or no resolution was asked for."""
    box = RESOLUTIONS[resolution or "original"]
    if box is None:
        return None
    w, h = frame
    k = min(max(box) / max(w, h), min(box) / min(w, h))
    if k >= 1:
        return None
    return max(2, 2 * round(w * k / 2)), max(2, 2 * round(h * k / 2))


def scale_filters(to: tuple[int, int]) -> list[str]:
    """The ffmpeg filters that make a picture ``to``'s size, with square pixels."""
    return [f"scale={to[0]}:{to[1]}:flags=lanczos", "setsar=1"]


def x264_args(quality: str | None) -> list[str]:
    step = QUALITIES[quality or "balanced"]
    return ["-crf", str(X264_CRF + step)] if step else []


def vaapi_args(quality: str | None) -> list[str]:
    return ["-qp", str(VAAPI_QP + QUALITIES[quality or "balanced"])]
