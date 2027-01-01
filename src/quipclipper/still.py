"""Save one frame of a video as a picture (M20), with the line spoken over it if asked.

The frame is the one a player shows at that time: the last one that starts at or before it,
not the next. It is written as it is shown (square pixels, rotation applied), and the line is
drawn in the style of burned-in subtitles (:func:`quipclipper.clip.render_clip_ass`).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

from quipclipper.burn import BurnStyle
from quipclipper.clip import (
    _URL_INPUT_FLAGS,
    _argv_path,
    _ass_filter,
    _is_url,
    _probe_streams,
    _shown_frame,
    plan_crop,
    plan_scale,
    render_clip_ass,
)
from quipclipper.crop import Crop
from quipclipper.encode import check_encode
from quipclipper.models import Cue, format_timestamp

# What --format / `format` takes -> the file's extension.
STILL_EXT = {"png": "png", "jpeg": "jpg"}
_ENCODE = {
    "png": ["-c:v", "png"],
    "jpeg": ["-c:v", "mjpeg", "-q:v", "2"],
}
_TIMEOUT = 300
# Containers round frame times (Matroska to the millisecond), so "one frame back" from a
# time exactly on a frame mustn't reach the frame before it.
_ROUNDING = 0.002
# How far past the last frame a time still gets it, in seconds.
_TAIL = 1.0


def _picture(source: str | Path) -> dict | None:
    """The first real video stream (cover art doesn't count), or None."""
    streams = _probe_streams(source, "V", fields="height,avg_frame_rate,color_space")
    return streams[0] if streams else None


def has_picture(source: str | Path) -> bool:
    """Whether ``source`` has video to take a frame of; cover art isn't video."""
    return _picture(source) is not None


def no_picture(name: str) -> str:
    return f"{name} has no video, so there is no frame to save."


def free_path(path: Path, taken=lambda _p: False) -> Path:
    """``path``, or its name with ``_2``, ``_3``… when a file (or ``taken``) has it."""
    n, out = 1, path
    while out.exists() or taken(out):
        n += 1
        out = path.with_name(f"{path.stem}_{n}{path.suffix}")
    return out


def lines_at(cues: list[Cue], at: float) -> list[Cue]:
    """The lines on screen at ``at`` (a time rounded to the millisecond may fall a hair
    before its line starts)."""
    return [c for c in cues if c.start - _ROUNDING <= at < c.end and c.text.strip()]


def _seek(at: float, frame_rate: str | None) -> float:
    """Where to seek so that the first frame decoded is the one shown at ``at``: just under
    one frame back. Without a frame rate, ``at`` itself (the next frame)."""
    num, _, den = (frame_rate or "").partition("/")
    try:
        length = float(den or 1) / float(num)
    except (ValueError, ZeroDivisionError):
        return max(0.0, at)
    return max(0.0, at - max(0.0, length - _ROUNDING))


def _filters(info: dict, fmt: str, draw: str | None,
             crop: list[str] | None = None, size: tuple[int, int] | None = None) -> str:
    """The crop, square pixels (at ``size``, when it is to be smaller) and RGB (where the
    line is drawn), then JPEG's own colours."""
    w, h = size or ("round(iw*sar)", "ih")
    scale = f"scale=w={w}:h={h}:flags=lanczos"
    if info.get("color_space", "unknown") == "unknown" and (info.get("height") or 0) >= 720:
        scale += ":in_color_matrix=bt709"  # what players assume for an untagged HD video
    chain = [*(crop or []), scale, "setsar=1", "format=rgb24"]
    if draw:
        chain.append(draw)
    if fmt == "jpeg":
        chain += ["scale=out_color_matrix=bt601:out_range=full", "format=yuvj420p"]
    return ",".join(chain)


def save_still(source: str | Path, at: float, out: str | Path, *, fmt: str = "png",
               burn_cues: list[Cue] | None = None, burn_style: BurnStyle | None = None,
               crop: Crop | None = None, resolution: str | None = None) -> Path:
    """Write the frame of ``source`` shown at ``at`` seconds to ``out`` as ``fmt`` (png or
    jpeg), replacing a file of that name.

    ``burn_cues`` are the source's lines: the one on screen at ``at`` is drawn into the
    picture (``burn_style``: its size and place), and with none there this fails rather
    than give a bare picture. ``crop`` keeps
    that part of the picture, as in a clip, with the line laid out inside it, and
    ``resolution`` makes it smaller as a clip's does (never larger). ``source``
    may be an http(s) stream URL, as in :func:`quipclipper.clip.cut_clip`."""
    if fmt not in STILL_EXT:
        raise ValueError(f"format must be one of {', '.join(STILL_EXT)}, got {fmt!r}")
    check_encode(resolution, None)
    if at < 0:
        raise ValueError("at must be 0 or more")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise RuntimeError(f"{tool} not found on PATH. Install ffmpeg to save a frame.")
    is_url = _is_url(source)
    if not is_url and not Path(source).is_file():
        raise RuntimeError(f"Video file not found: {source}")
    info = _picture(source)
    if info is None:
        raise RuntimeError(no_picture("This source" if is_url else Path(source).name))

    crop_chain, frame = plan_crop(source, crop) if crop is not None else (None, None)
    scale, frame = plan_scale(source, resolution, frame) if resolution else (None, frame)

    ass = None
    if burn_cues is not None:
        # One picture has no clock to keep: the line covers whatever time the frame gets.
        shown = [Cue(c.index, 0.0, 10.0, c.text) for c in lines_at(burn_cues, at)]
        frame = frame or _shown_frame(source)
        ass = render_clip_ass(shown, window_start=0.0, window_end=10.0, frame=frame,
                              look=burn_style or BurnStyle())
        if ass is None:
            raise RuntimeError(f"No subtitle line is on screen at {format_timestamp(at)}.")

    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    ass_file: Path | None = None
    part = out.with_name(f".{out.name}.part")  # only a finished picture takes the name
    part.unlink(missing_ok=True)
    try:
        draw = None
        if ass is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".ass", delete=False,
                                             encoding="utf-8") as tmp:
                tmp.write(ass)
            ass_file = Path(tmp.name)
            draw = _ass_filter(ass_file, frame)
        # -update 1: the name is the file's, never a %d pattern.
        def grab(seek: float, *count: str) -> subprocess.CompletedProcess:
            args = ["ffmpeg", "-nostdin", "-y", "-v", "error",
                    *(_URL_INPUT_FLAGS if is_url else []),
                    "-ss", f"{seek:.6f}", "-i", _argv_path(source),
                    "-map", "0:V:0", *count, "-vf", _filters(
                        info, fmt, draw, crop_chain, frame if scale else None),
                    *_ENCODE[fmt], "-f", "image2", "-update", "1", _argv_path(part)]
            try:
                return subprocess.run(args, capture_output=True, text=True, timeout=_TIMEOUT)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(
                    f"ffmpeg timed out saving the frame after {_TIMEOUT}s.") from exc

        proc = grab(_seek(at, info.get("avg_frame_rate")), "-frames:v", "1")
        if proc.returncode == 0 and not part.is_file():
            # At the very end a player holds the last frame (the sound often runs a little
            # longer): each frame from there on overwrites the one before.
            proc = grab(max(0.0, at - _TAIL))
        if proc.returncode != 0:
            if draw and "No such filter: 'ass'" in proc.stderr:
                raise RuntimeError("This ffmpeg can't draw subtitles: it was built without "
                                   "libass. Install one that has it (`ffmpeg -filters` lists "
                                   "`ass`).")
            raise RuntimeError(f"ffmpeg failed:\n{proc.stderr.strip()}")
        if not part.is_file():  # ffmpeg calls an empty range a success
            raise RuntimeError(f"There is no frame at {format_timestamp(at)}: "
                               "the video ends before it.")
        part.replace(out)
    finally:
        part.unlink(missing_ok=True)
        if ass_file is not None:
            ass_file.unlink(missing_ok=True)
    return out
