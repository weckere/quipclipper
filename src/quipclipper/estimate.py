"""About how large a re-encoded video clip will be (M20), before it is cut.

The encoder is told a quality, not a size, so nobody knows the size until it is made: it
depends on what moves in the picture. The best hint at hand is the source, whose own encoder
met the same picture, so the estimate starts from the bitrate the source spends on the very
seconds of the clip and scales it by what was measured on trial encodes:

    1080p rate   = 5.4 Mbit/s x (source rate, as if 1080p H.264 / 10 Mbit/s) ^ 0.6
    video rate   = 1080p rate x (pixels / 1080p's) ^ 0.8 x 2 ^ (-quality steps / 5)
    size         = (video rate + AAC's rate for each audio stream kept) x length

A crop takes its share of the pixels' bits instead (power 1): it cuts detail away, where
scaling down packs it. In the trials it came within a factor of two or so either way
(docs/DESIGN_NOTES.md, section 8), which is what "about" means here.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from quipclipper.clip import (
    _PROBE_TIMEOUT,
    ClipRange,
    _argv_path,
    _is_url,
    _picture_size,
    _probe_streams,
    plan_crop,
)
from quipclipper.crop import Crop
from quipclipper.encode import QUALITIES, check_encode, fit

_HD = 1920 * 1080
_SOURCE_RATE = 10e6  # also assumed when the source's own can't be read
_CLIP_RATE = 5.4e6
_RATE_POWER = 0.6
_SIZE_POWER = 0.8
# How much H.264 a source's bits are worth, for codecs that do more with them, or less.
_CODEC_WORTH = {"hevc": 1.3, "vp9": 1.3, "av1": 1.3, "mpeg2video": 0.5}
# h264_vaapi at a fixed QP spends more than x264 does for the same look. Not measured: an
# assumption until someone compares clips made on such a machine.
_VAAPI_MORE = 1.5
# ffmpeg's AAC encoder, left to itself: bits per second by channel count.
_AAC_RATE = {1: 69_000, 2: 128_000, 6: 341_000, 8: 469_000}
_SAMPLE = 10.0  # seconds of the source read to learn its bitrate there


@dataclass(frozen=True)
class SizeEstimate:
    bytes: int
    seconds: float
    width: int  # the clip's picture
    height: int

    @property
    def text(self) -> str:
        return about_size(self.bytes)

    def as_dict(self) -> dict:
        return {"bytes": self.bytes, "text": self.text, "seconds": round(self.seconds, 3),
                "width": self.width, "height": self.height}


def about_size(size: float) -> str:
    """"about 3.4 MB": two digits, since an estimate has no more to give."""
    for unit, step in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        value = float(f"{size / step:.2g}")
        if value >= 1 or unit == "KB":
            return f"about {max(value, 1):.{1 if value < 10 else 0}f} {unit}"
    raise AssertionError("unreachable")


def _source_rate(source: str | Path, rng: ClipRange, frame_rate: str | None) -> float | None:
    """The bits per second the source's video has at the start of ``rng`` (from the keyframe
    before it), or None when that can't be read."""
    num, _, den = (frame_rate or "").partition("/")
    span = f"{rng.start:.3f}%{min(rng.end, rng.start + _SAMPLE):.3f}"
    try:
        fps = float(num) / float(den or 1)
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "V:0", "-show_entries", "packet=size",
             "-of", "csv=p=0", "-read_intervals", span, _argv_path(source)],
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
        sizes = [int(line.strip(" ,")) for line in proc.stdout.splitlines() if line.strip(" ,")]
    except (ValueError, ZeroDivisionError, OSError, subprocess.TimeoutExpired):
        return None
    return sum(sizes) * 8 * fps / len(sizes) if sizes and fps > 0 and sum(sizes) else None


def video_rate(source_rate: float | None, codec: str, source: int, kept: int, made: int,
               quality: str | None = None, encoder: str = "libx264") -> float:
    """The clip's video bitrate, by the module's formula. ``source``, ``kept`` (by a crop)
    and ``made`` are pixel counts."""
    as_hd = ((source_rate * _CODEC_WORTH.get(codec, 1.0) * (_HD / source) ** _SIZE_POWER)
             if source_rate else _SOURCE_RATE)
    rate = _CLIP_RATE * (as_hd / _SOURCE_RATE) ** _RATE_POWER
    rate *= (source / _HD) ** _SIZE_POWER * (kept / source) * (made / kept) ** _SIZE_POWER
    rate *= 2 ** (-QUALITIES[quality or "balanced"] / 5)
    return rate * _VAAPI_MORE if encoder == "h264_vaapi" else rate


def _audio_rate(source: str | Path, audio_indices: list[int] | None) -> float:
    streams = _probe_streams(source, "a", fields="channels")
    if audio_indices:
        streams = [streams[i] for i in audio_indices if i < len(streams)]
    counts = [s.get("channels") or 2 for s in streams]
    return sum(_AAC_RATE.get(n, 64_000 * n) for n in counts)


def estimate_clip(source: str | Path, rng: ClipRange, *, crop: Crop | None = None,
                  resolution: str | None = None, quality: str | None = None,
                  audio_indices: list[int] | None = None,
                  video_encoder: str = "libx264") -> SizeEstimate:
    """About how large :func:`quipclipper.clip.cut_clip` makes a re-encoded video clip with
    these options. Reads at most a few seconds of the source; RuntimeError when it has no
    video. Burned-in lines aren't counted: they add next to nothing."""
    check_encode(resolution, quality)
    size = _picture_size(source, "V:0")
    if size is None:
        name = "This source" if _is_url(source) else Path(source).name
        raise RuntimeError(f"{name} has no video, so there is no clip size to estimate.")
    shown = kept = size[:2]
    if crop is not None:
        _, kept = plan_crop(source, crop)
    made = fit(kept, resolution) or kept
    (info, *_rest) = _probe_streams(source, "V:0", fields="codec_name,avg_frame_rate") or [{}]
    video = video_rate(_source_rate(source, rng, info.get("avg_frame_rate")),
                       info.get("codec_name", ""), shown[0] * shown[1], kept[0] * kept[1],
                       made[0] * made[1], quality, video_encoder)
    total = (video + _audio_rate(source, audio_indices)) * rng.duration / 8
    return SizeEstimate(round(total), rng.duration, *made)
