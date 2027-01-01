"""Compute clip boundaries and cut them out with ffmpeg.

Lossless mode (the default for audio/video) uses ffmpeg stream copy (``-c copy``)
so the original encoded bytes are copied straight through — no re-encode, no
quality loss, and very fast. The tradeoff, inherent to every codec, is that a
copy can only start at a keyframe: with ``-ss`` placed before ``-i`` ffmpeg snaps
the start to the nearest keyframe at or before the requested time, so a lossless
clip may begin a fraction early. For dialogue clips that is just a little extra
lead-in (and we already pad the start), so it is a non-issue. When you need
frame-exact boundaries or a specific codec/container, pass ``lossless=False`` to
re-encode. GIF output is always a re-encode.

Channel splitting (:func:`split_audio_channels`) is the one operation that cannot
be a stream copy: pulling individual channels out of a surround mix requires
decoding it. It writes one file per channel group (stereo pairs plus mono centre/
LFE), as lossless WAV/FLAC or re-encoded back to the source codec.
"""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from quipclipper import waveform
from quipclipper.burn import BurnStyle
from quipclipper.crop import Crop, crop_filters
from quipclipper.encode import (
    asks_encode,
    check_encode,
    fit,
    scale_filters,
    vaapi_args,
    x264_args,
)
from quipclipper.waveform import pan_filter
from quipclipper.models import Cue, Match, format_timestamp

# The render node used for VAAPI / Intel Quick Sync hardware H.264 encoding.
DEFAULT_VAAPI_DEVICE = "/dev/dri/renderD128"

# Subprocess timeouts (seconds). Cutting/splitting a clip can legitimately take a
# while (a long re-encode), so it gets a generous ceiling; a stream probe should
# return almost immediately, so it gets a short one. Either way a wedged
# ffmpeg/ffprobe eventually raises instead of hanging the caller forever.
_CUT_TIMEOUT = 3600
_PROBE_TIMEOUT = 60


def _argv_path(p: str | Path) -> str:
    """Stringify a path for an ffmpeg/ffprobe argv slot, guarding a leading dash.
    A relative filename that starts with ``-`` (e.g. ``-weird.mkv``) would be
    parsed as an option, so prefix ``./``; absolute paths are left as-is."""
    s = str(p)
    if s.startswith("-"):
        return "./" + s
    return s


def _is_url(source: str | Path) -> bool:
    """True for an http(s) source ffmpeg should read over the network (e.g. a
    resolved YouTube stream URL) rather than a local file."""
    return isinstance(source, str) and source.startswith(("http://", "https://"))


# Keep a network input alive across transient stalls — googlevideo streams in
# particular drop connections mid-transfer.
_URL_INPUT_FLAGS = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]


@functools.lru_cache(maxsize=None)
def vaapi_h264_available(device: str = DEFAULT_VAAPI_DEVICE) -> bool:
    """True if the host can hardware-encode H.264 via VAAPI (Intel Quick Sync) on
    *device*. Probed once per device with a tiny test encode; callers fall back to
    software ``libx264`` when this is False (no render node, no driver, or an
    ffmpeg built without vaapi). Pass ``video_encoder="h264_vaapi"`` +
    ``vaapi_device`` to :func:`cut_clip` when it returns True."""
    if not device or not Path(device).exists() or shutil.which("ffmpeg") is None:
        return False
    try:
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-vaapi_device", device,
             "-f", "lavfi", "-i", "testsrc=size=64x64:rate=1:duration=1",
             "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-f", "null", "-"],
            capture_output=True, timeout=20,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False

# Source audio codec -> a container extension that can hold it via stream copy.
LOSSLESS_AUDIO_EXT = {
    "aac": "m4a",
    "alac": "m4a",
    "ac3": "ac3",
    "eac3": "eac3",
    "mp3": "mp3",
    "opus": "opus",
    "vorbis": "ogg",
    "flac": "flac",
    "dts": "dts",
    "truehd": "thd",
    "pcm_s16le": "wav",
    "pcm_s24le": "wav",
    "pcm_s32le": "wav",
}
# Matroska holds essentially any codec, so it is the safe lossless fallback.
FALLBACK_AUDIO_EXT = "mka"
LOSSLESS_VIDEO_EXT = "mkv"
# Extensions used when re-encoding instead of stream-copying.
REENCODE_EXT = {"audio": "mp3", "video": "mp4"}

# Full-mix lossless audio re-encode: decode one audio stream and write all its
# channels (e.g. 5.1) to a single WAV/FLAC file. Unlike stream-copy passthrough
# this re-wraps to a lossless PCM/FLAC codec, and unlike --split-channels it
# keeps the surround mix intact in one file. (encoder, extension) per format.
FULLMIX_AUDIO = {
    "wav": ("pcm_s24le", "wav"),
    "flac": ("flac", "flac"),
}

# Codecs we can re-encode back to when splitting with --split-format original.
ORIGINAL_ENCODER_OK = {"ac3", "eac3", "aac", "mp3", "flac", "opus", "vorbis"}

# ffmpeg's built-in encoders for opus/vorbis/mp3 are experimental (or absent) and
# ffmpeg aborts on ``-c:a opus``/``-c:a vorbis`` unless you opt into the native
# encoder; the libopus/libvorbis/libmp3lame external encoders are the real ones.
# Map a source codec name to the encoder ffmpeg should actually use (codecs not
# listed encode fine under their own name — ac3, eac3, aac, flac).
CODEC_ENCODER = {"opus": "libopus", "vorbis": "libvorbis", "mp3": "libmp3lame"}

# Channel names for the common ffmpeg layouts, used to split surround audio.
LAYOUT_CHANNELS = {
    "mono": ["FC"],
    "stereo": ["FL", "FR"],
    "2.1": ["FL", "FR", "LFE"],
    "3.0": ["FL", "FR", "FC"],
    "3.0(back)": ["FL", "FR", "BC"],
    "4.0": ["FL", "FR", "FC", "BC"],
    "quad": ["FL", "FR", "BL", "BR"],
    "quad(side)": ["FL", "FR", "SL", "SR"],
    "4.1": ["FL", "FR", "FC", "LFE", "BC"],
    "5.0": ["FL", "FR", "FC", "BL", "BR"],
    "5.0(side)": ["FL", "FR", "FC", "SL", "SR"],
    "5.1": ["FL", "FR", "FC", "LFE", "BL", "BR"],
    "5.1(side)": ["FL", "FR", "FC", "LFE", "SL", "SR"],
    "6.0": ["FL", "FR", "FC", "BC", "SL", "SR"],
    "6.1": ["FL", "FR", "FC", "LFE", "BC", "SL", "SR"],
    "7.0": ["FL", "FR", "FC", "BL", "BR", "SL", "SR"],
    "7.1": ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"],
    "7.1(wide)": ["FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC"],
    "7.1(wide-side)": ["FL", "FR", "FC", "LFE", "SL", "SR", "FLC", "FRC"],
}
# Fallback when only a channel count is known.
COUNT_LAYOUT = {1: "mono", 2: "stereo", 3: "2.1", 4: "quad", 6: "5.1", 8: "7.1"}

# Stereo pairs to keep together when splitting, in preferred order.
CHANNEL_PAIRS = [
    ("front", ("FL", "FR")),
    ("front_center", ("FLC", "FRC")),
    ("side", ("SL", "SR")),
    ("back", ("BL", "BR")),
]
# Friendly labels for standalone (mono) channels.
MONO_LABELS = {"FC": "center", "LFE": "lfe", "BC": "back_center"}


@dataclass(frozen=True)
class ClipRange:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


def compute_range(
    match: Match,
    *,
    before: float = 0.5,
    after: float = 0.5,
) -> ClipRange:
    """Clip the matched cues' own span, padded by `before`/`after` seconds.

    `before` extends the start earlier; `after` extends the end later. The start
    is clamped to 0 so padding before the opening line never goes negative.
    """
    start = max(0.0, match.start - before)
    end = match.end + after
    return ClipRange(start=start, end=end)


# --- probing -----------------------------------------------------------------


def probe_audio_streams(source: str | Path) -> list[str]:
    """Return the codec name of every audio stream, in order (empty if unknown)."""
    return [s.get("codec_name", "") for s in _probe_streams(source, "a")]


def channels_for_layout(layout: str | None, count: int | None = None) -> list[str] | None:
    """Resolve channel names (FL, FR, FC, …) from an ffprobe channel-layout
    string, falling back to the channel count. None if neither is recognised."""
    if layout and layout.strip() in LAYOUT_CHANNELS:
        return list(LAYOUT_CHANNELS[layout.strip()])
    if isinstance(count, int) and count in COUNT_LAYOUT:
        return list(LAYOUT_CHANNELS[COUNT_LAYOUT[count]])
    return None


def probe_channel_layout(source: str | Path, audio_index: int = 0) -> list[str] | None:
    """Return the channel names of one audio stream (e.g. FL, FR, FC, LFE, ...)."""
    streams = _probe_streams(source, f"a:{audio_index}", fields="channels,channel_layout")
    if not streams:
        return None
    info = streams[0]
    return channels_for_layout(info.get("channel_layout"), info.get("channels"))


def _probe_streams(source: str | Path, selector: str, fields: str = "codec_name") -> list[dict]:
    if shutil.which("ffprobe") is None:
        return []
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", selector,
        "-show_entries", f"stream={fields}",
        "-of", "json", _argv_path(source),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return []
    if proc.returncode != 0:
        return []
    try:
        return json.loads(proc.stdout or "{}").get("streams", [])
    except json.JSONDecodeError:
        return []


# --- output naming -----------------------------------------------------------


def output_extension(
    kind: str, *, lossless: bool, audio_codecs: list[str] | None = None
) -> str:
    """Pick a file extension appropriate for the kind and copy/encode mode.

    Lossless audio uses the source codec's natural single-stream container only
    when there is exactly one audio stream of a known codec; with multiple audio
    streams (e.g. a 5.1 EAC3 track plus a stereo commentary) it falls back to
    Matroska (.mka), which can hold any number of streams of any codec losslessly.
    """
    if kind == "gif":
        return "gif"
    if not lossless:
        return REENCODE_EXT[kind]
    if kind == "video":
        return LOSSLESS_VIDEO_EXT
    codecs = audio_codecs or []
    if len(codecs) == 1 and codecs[0] in LOSSLESS_AUDIO_EXT:
        return LOSSLESS_AUDIO_EXT[codecs[0]]
    return FALLBACK_AUDIO_EXT


def _timestamp_slug(seconds: float) -> str:
    # Whole-second slug (HH-MM-SS) for clip filenames — no millisecond suffix.
    return format_timestamp(round(seconds)).split(".", 1)[0].replace(":", "-")


def _srt_timestamp(seconds: float) -> str:
    if seconds < 0:
        seconds = 0.0
    millis = round(seconds * 1000)
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def render_clip_srt(cues: list[Cue], *, window_start: float, window_end: float) -> str:
    """Render an SRT covering `cues` overlapping the window, shifted to start at 0.

    `window_start` is the clip's reference time (the keyframe the copy begins on),
    so subtitles line up with the lossless video.
    """
    blocks: list[str] = []
    n = 0
    for c in cues:
        if c.end <= window_start or c.start >= window_end:
            continue
        start = max(c.start, window_start) - window_start
        end = min(c.end, window_end) - window_start
        n += 1
        blocks.append(f"{n}\n{_srt_timestamp(start)} --> {_srt_timestamp(end)}\n{c.text}\n")
    return "\n".join(blocks)


# --- burned-in subtitles ------------------------------------------------------

# One plain style for every source (docs/DESIGN_NOTES.md, section 8): white with a black
# outline, centred; its size and place are BurnStyle's. "sans-serif" is whatever font the system has for it, with its
# fallbacks for other scripts.
_BURN_STYLE = ("Style: Default,sans-serif,{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,"
               "0,0,0,0,100,100,0,0,1,{outline},{shadow},{alignment},{side},{side},{edge},1")
# The frame assumed when the source can't be probed.
_BURN_FRAME = (1920, 1080)


def _ass_timestamp(seconds: float) -> str:
    cs = round(max(0.0, seconds) * 100)
    return f"{cs // 360_000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_text(text: str) -> str:
    """Plain text for an ASS event. A backslash would start an escape, so a word joiner
    (which draws nothing) follows it; a brace would open an override block, so it is escaped."""
    text = text.replace("\\", "\\\u2060").replace("{", "\\{")
    return "\\N".join(text.splitlines())


def render_clip_ass(cues: list[Cue], *, window_start: float, window_end: float,
                    frame: tuple[int, int] = _BURN_FRAME,
                    look: BurnStyle = BurnStyle()) -> str | None:
    """The ASS file that burns ``cues`` into a clip of the window: the lines overlapping
    it, shifted so the clip starts at 0, or None when there are none.

    ``frame`` is the picture as it is shown (width, height). The text is sized to it, and by
    its width in a picture taller than 4:3, so a phone video's lines aren't huge. ``look``
    makes it smaller or larger, or puts it at the top."""
    events: list[str] = []
    seen = set()
    for c in cues:
        if c.end <= window_start or c.start >= window_end or not c.text.strip():
            continue
        start = _ass_timestamp(max(c.start, window_start) - window_start)
        end = _ass_timestamp(min(c.end, window_end) - window_start)
        line = f"Dialogue: 0,{start},{end},Default,,0,0,0,,{_ass_text(c.text)}"
        if line not in seen:  # ASS files stack copies of a line for glow and shadow
            seen.add(line)
            events.append(line)
    if not events:
        return None
    w, h = frame
    unit = min(h, 0.75 * w) / 1080
    style = _BURN_STYLE.format(
        size=round(62 * look.scale * unit, 1), outline=round(3 * look.scale * unit, 2),
        shadow=round(1 * look.scale * unit, 2), alignment=look.alignment,
        side=round(0.05 * w), edge=round(0.05 * h))
    return "\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        style, "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        *events, ""])


def _picture_size(source: str | Path, selector: str = "v:0") -> tuple[int, int, bool] | None:
    """The size a video stream is shown at (pixel shape and rotation applied) and whether its
    pixels are square already. None when there is no such stream, or its size is unknown."""
    streams = _probe_streams(
        source, selector,
        fields="width,height,sample_aspect_ratio:stream_side_data=rotation")
    try:
        info = streams[0]
        w, h = int(info["width"]), int(info["height"])
        num, _, den = info.get("sample_aspect_ratio", "1:1").partition(":")
        square = True
        if int(num) > 0 and int(den) > 0:
            square = int(num) == int(den)
            w = round(w * int(num) / int(den))
        turn = next((d["rotation"] for d in info.get("side_data_list", ()) if "rotation" in d), 0)
    except (IndexError, KeyError, ValueError, TypeError):
        return None
    if w <= 0 or h <= 0:
        return None
    return (h, w, square) if round(turn) % 180 else (w, h, square)


def _shown_frame(source: str | Path) -> tuple[int, int]:
    """The size of the first video stream as it is shown, or a usual one when unknown."""
    size = _picture_size(source)
    return size[:2] if size else _BURN_FRAME


def plan_crop(source: str | Path, crop: Crop) -> tuple[list[str], tuple[int, int]]:
    """:func:`crop_filters` for ``source``. RuntimeError when it has no video (cover art
    isn't video) or the crop is too small in it."""
    size = _picture_size(source, "V:0")
    if size is None:
        name = "This source" if _is_url(source) else Path(source).name
        raise RuntimeError(f"{name} has no video, so there is nothing to crop.")
    try:
        return crop_filters(crop, size[:2], size[2])
    except ValueError as exc:
        raise RuntimeError(str(exc)) from None


def plan_scale(source: str | Path, resolution: str | None, frame: tuple[int, int] | None = None,
               ) -> tuple[list[str], tuple[int, int] | None]:
    """The filters that bring the picture (``frame``, when a crop already set its size) down
    to ``resolution``, and the size it then has. No filters when it is no larger than that;
    no size either when the source has no video."""
    if frame is None:
        size = _picture_size(source, "V:0")
        if size is None:
            return [], None
        frame = size[:2]
    to = fit(frame, resolution)
    return (scale_filters(to), to) if to else ([], frame)


def _ass_filter(path: str | Path, frame: tuple[int, int]) -> str:
    """The filter that draws the ASS file ``path``. ``original_size`` is the shown picture's,
    so the letters keep their shape on a video with non-square pixels (a DVD)."""
    # Quoted twice: once as an option's value, once in the filtergraph.
    value = re.sub(r"([\\':])", r"\\\1", str(path))
    value = re.sub(r"([\\'\[\],;])", r"\\\1", value)
    return f"ass=filename={value}:original_size={frame[0]}x{frame[1]}"


# --- channel grouping --------------------------------------------------------


def group_channels(channels: list[str], *, include_lfe: bool = True) -> list[tuple[str, list[str]]]:
    """Group channels into stereo pairs plus standalone mono channels.

    e.g. 5.1 [FL,FR,FC,LFE,BL,BR] ->
        [("front",[FL,FR]), ("back",[BL,BR]), ("center",[FC]), ("lfe",[LFE])]

    With `include_lfe=False` the low-frequency-effects channel is dropped.
    """
    chans = [c for c in channels if include_lfe or c != "LFE"]
    present = set(chans)
    used: set[str] = set()
    groups: list[tuple[str, list[str]]] = []
    for label, (left, right) in CHANNEL_PAIRS:
        if left in present and right in present:
            groups.append((label, [left, right]))
            used.update((left, right))
    for ch in chans:  # remaining channels, in original order, as mono files
        if ch in used:
            continue
        groups.append((MONO_LABELS.get(ch, ch.lower()), [ch]))
        used.add(ch)
    return groups


# Map a channel-group label (from group_channels) to a user-facing category,
# so callers can export just some groups (e.g. only centre + surround).
_SPLIT_CATEGORY = {
    "front": "front",
    "front_center": "front",
    "center": "center",
    "lfe": "lfe",
    "side": "surround",
    "back": "surround",
}


def group_category(label: str) -> str:
    """Bucket a channel-group label into center | front | surround | lfe."""
    return _SPLIT_CATEGORY.get(label, "surround")


# --- one channel selection (the web app's Channels picker) ----------------------

# The value that means "every channel, as the stream has them" (no pan filter).
WHOLE = "whole"
# Names for single channels, as the Channels picker shows them.
CHANNEL_LABELS = {
    "FL": "Left", "FR": "Right", "FC": "Center", "LFE": "LFE",
    "BL": "Back left", "BR": "Back right", "SL": "Side left", "SR": "Side right",
    "BC": "Back center", "FLC": "Left of center", "FRC": "Right of center",
}
# Names for channel groups (group_channels labels, plus the "surround" category).
GROUP_LABELS = {
    "front": "Front (L/R)", "front_center": "Front center (L/R)",
    "side": "Surround (side)", "back": "Surround (back)", "surround": "Surround",
    "center": "Center", "lfe": "LFE", "back_center": "Back center",
}


def select_channels(channels: list[str], chan: str | None) -> list[str] | None:
    """The channels one Channels-picker value stands for, in ``channels`` (a stream's
    channel names, e.g. from :func:`probe_channel_layout`).

    ``chan`` is ``whole`` (every channel), a group label from :func:`group_channels`
    (front, back, center, …), a category from :func:`group_category` (surround: the
    first surround pair) or one channel's name (FL, FR, FC, LFE, BL, …, any case).
    None when the stream has no such channel or group, so nothing is ever guessed."""
    if not chan or chan == WHOLE:
        return list(channels)
    for label, chans in group_channels(channels):
        if label == chan or group_category(label) == chan:
            return chans
    name = chan.upper()
    return [name] if name in channels else None


def channel_pan_filter(channels: list[str], chan: str | None) -> str | None:
    """:func:`pan_filter` for a picker value, or None for ``whole`` and for a value the
    stream doesn't have (callers decide whether that is an error)."""
    if not chan or chan == WHOLE:
        return None
    chans = select_channels(channels, chan)
    return pan_filter(chans) if chans else None


def channel_choices(channels: list[str] | None) -> list[dict[str, str]]:
    """What the Channels picker offers for a stream: ``whole`` first, then each group of
    group from :func:`group_channels` that isn't the whole stream (front, back,
    center, lfe, …), then each channel of a pair on its own (Left, Right, Back left,
    …). Stereo gives Both, Left, Right; a mono stream or an unknown layout gives nothing (the picker stays hidden)."""
    if not channels or len(channels) < 2:
        return []
    out = [{"value": WHOLE, "label": "Both" if len(channels) == 2 else "All channels"}]
    paired: list[str] = []
    for label, chans in group_channels(channels):
        if len(chans) == len(channels):
            paired += chans  # stereo: the pair is the whole stream
            continue
        out.append({"value": label, "label": GROUP_LABELS.get(label, label)})
        if len(chans) > 1:
            paired += chans
    # Channels already offered on their own as a group (center, lfe) aren't repeated.
    for ch in channels:
        if ch in paired:
            out.append({"value": ch, "label": CHANNEL_LABELS.get(ch, ch)})
    return out


def channel_slug(chan: str) -> str:
    """A filename part for a picker value: the group label, or the channel's name
    (``FL`` -> ``left``, ``BL`` -> ``back_left``)."""
    name = CHANNEL_LABELS.get(chan.upper())
    if name and chan.upper() == chan:
        return name.lower().replace(" ", "_")
    return chan.lower()


def _audio_map_args(audio_indices: list[int] | None, *, optional: bool) -> list[str]:
    if audio_indices:
        out: list[str] = []
        for i in audio_indices:
            out += ["-map", f"0:a:{i}"]
        return out
    return ["-map", "0:a?" if optional else "0:a"]


# --- single-file cut ---------------------------------------------------------


def _ffmpeg_args(
    *,
    source: str | Path,
    rng: ClipRange,
    kind: str,
    out: Path,
    lossless: bool,
    fps: int,
    width: int,
    audio_indices: list[int] | None = None,
    embed_subs: Path | None = None,
    audio_codec: str | None = None,
    default_sub_index: int | None = None,
    sub_count: int = 0,
    video_encoder: str = "libx264",
    vaapi_device: str | None = None,
    aux_audio: str | None = None,
    audio_rates: list[int] | None = None,
    burn_filter: str | None = None,
    crop: list[str] | None = None,
    scale: list[str] | None = None,
    quality: str | None = None,
) -> list[str]:
    """The ffmpeg command for one cut.

    ``crop`` (:func:`plan_crop`'s filters) comes first in a re-encoded video or a GIF, so
    the subtitles are drawn on, and the GIF's width is that of, the cropped picture.
    ``scale`` (:func:`plan_scale`'s) follows it in a video, before the subtitles: they are
    drawn at the size they are seen at. Both run on the CPU, so VAAPI gets a finished
    picture to upload. ``quality`` (:mod:`quipclipper.encode`) moves the encoder's setting;
    None and ``balanced`` leave it.

    ``burn_filter`` (:func:`_ass_filter`) draws subtitles into a re-encoded video. Its
    times count from ``rng.start``: with ``-ss`` before ``-i`` a decoded frame at the
    start of the cut has time 0.

    ``audio_rates`` (the sample rates of the audio streams the clip keeps, in output
    order) makes a re-encoded cut sample-exact: the audio is decoded from the anchor
    before the start and trimmed by counting samples (:func:`waveform.anchor`), as the
    waveform's snaps decode, while the video keeps its own frame-exact seek."""
    head = ["ffmpeg", "-nostdin", "-y", "-v", "error"]
    url_flags = _URL_INPUT_FLAGS if _is_url(source) else []
    inputs = url_flags + ["-ss", f"{rng.start:.6f}", "-i", _argv_path(source)]
    # A separate audio stream fetched alongside a video-only source (a DASH pair,
    # e.g. resolved YouTube stream URLs): second input, seeked to the same spot.
    aux_input = None
    if aux_audio is not None:
        aux_flags = _URL_INPUT_FLAGS if _is_url(aux_audio) else []
        inputs += aux_flags + ["-ss", f"{rng.start:.6f}", "-i", _argv_path(aux_audio)]
        aux_input = 1
    subs_input = None
    if kind == "video" and lossless and embed_subs is not None:
        # The sidecar SRT is pre-trimmed and time-shifted to the clip (see
        # cut_clip), so it is muxed WITHOUT -ss — ffmpeg's text-subtitle seeking
        # is unreliable, and these timestamps already align with the output.
        inputs += ["-i", _argv_path(embed_subs)]
        subs_input = 2 if aux_input is not None else 1
    dur = ["-t", f"{rng.duration:.6f}"]
    out_arg = _argv_path(out)

    anchored = (bool(audio_rates) and aux_audio is None and kind != "gif"
                and (not lossless or audio_codec is not None))
    audio_in: list[str] = []
    trims: list[str] = []
    if anchored:
        a0 = waveform.anchor(rng.start)
        audio_in = url_flags + (["-ss", f"{a0:.6f}"] if a0 > 0 else []) + ["-i", _argv_path(source)]
        for j, rate in enumerate(audio_rates or ()):
            trims += [f"-filter:a:{j}", waveform.anchor_filter(
                round((round(rng.start, 6) - a0) * rate), rate)]

    if kind == "gif":
        # Scale and cap fps; height -1 preserves aspect ratio. Always re-encoded.
        vf = ",".join([*(crop or []), f"fps={fps}", f"scale={width}:-1:flags=lanczos"])
        return head + inputs + dur + ["-an", "-vf", vf, out_arg]

    if kind == "audio" and audio_codec is not None:
        # Full-mix lossless re-encode of ONE audio stream, all channels kept
        # (no -ac downmix), so a 5.1 source becomes a 5.1 WAV/FLAC. WAV/FLAC
        # containers hold a single stream, so map exactly one (first selected
        # or a:0). ffmpeg writes WAVE_FORMAT_EXTENSIBLE with the channel mask.
        enc = FULLMIX_AUDIO[audio_codec][0]
        idx = audio_indices[0] if audio_indices else 0
        if anchored:
            return head + audio_in + dur + ["-map", f"0:a:{idx}"] + trims + ["-c:a", enc, out_arg]
        return head + inputs + dur + ["-map", f"0:a:{idx}", "-c:a", enc, out_arg]

    if lossless:
        # -avoid_negative_ts make_zero cleans up timestamps after a keyframe seek.
        # -map 0:a copies ALL audio streams (every language/commentary track) and
        # -c copy preserves each one's exact bitstream and channel layout (5.1/7.1).
        common = ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        if kind == "audio":
            return head + inputs + dur + _audio_map_args(audio_indices, optional=False) + common + [out_arg]
        if aux_input is not None:
            # DASH pair: video from input 0, audio from input 1. No 0:s? — a
            # video-only stream carries no subtitles.
            maps = ["-map", "0:v:0", "-map", f"{aux_input}:a:0"]
        else:
            # video: keep all video, audio and (embedded) subtitle tracks
            maps = ["-map", "0:v?"] + _audio_map_args(audio_indices, optional=True) + ["-map", "0:s?"]
        if subs_input is not None:
            maps += ["-map", f"{subs_input}:0"]
        # Default-subtitle flag (B17c): mark the selected output subtitle default,
        # clear the rest. Output subtitle order follows input order, so s:N is the
        # selected embedded track.
        disp: list[str] = []
        if default_sub_index is not None and sub_count:
            for i in range(sub_count):
                disp += [f"-disposition:s:{i}", "default" if i == default_sub_index else "0"]
        return head + inputs + dur + maps + common + disp + [out_arg]

    # re-encode (no subtitle handling here — that is a lossless feature)
    if kind == "audio":
        if anchored:
            maps = _audio_map_args(audio_indices, optional=False) if audio_indices else ["-map", "0:a:0"]
            return head + audio_in + dur + maps + trims + [out_arg]
        maps = _audio_map_args(audio_indices, optional=False) if audio_indices else ["-vn"]
        return head + inputs + dur + maps + [out_arg]
    if aux_input is not None:
        maps = ["-map", "0:v:0", "-map", f"{aux_input}:a:0"]
    elif anchored:
        # Video from input 0 (seeked to the start), audio from input 1 (anchored).
        inputs = inputs + audio_in
        maps = ["-map", "0:v:0?"] + [m.replace("0:a", "1:a", 1) if m.startswith("0:a") else m
                                      for m in _audio_map_args(audio_indices, optional=True)]
        maps += trims
    else:
        maps = ["-map", "0:v:0?"] + _audio_map_args(audio_indices, optional=True)
    draw = [*(crop or []), *(scale or []), *([burn_filter] if burn_filter else [])]
    if video_encoder == "h264_vaapi":
        # Intel Quick Sync via VAAPI: initialise the render node, upload frames to
        # the GPU, and encode there. cut_clip retries on libx264 if this fails.
        dev = ["-vaapi_device", vaapi_device] if vaapi_device else []
        return (head + dev + inputs + dur + maps
                + ["-vf", ",".join([*draw, "format=nv12,hwupload"]),
                   "-c:v", "h264_vaapi", *vaapi_args(quality),
                   "-c:a", "aac", "-movflags", "+faststart", out_arg])
    vf = ["-vf", ",".join(draw)] if draw else []
    return (head + inputs + dur + maps + vf
            + ["-c:v", "libx264", *x264_args(quality), "-c:a", "aac", "-movflags", "+faststart", out_arg])


def cut_clip(
    source: str | Path,
    rng: ClipRange,
    *,
    kind: str = "audio",
    lossless: bool = True,
    out: str | Path | None = None,
    fps: int = 15,
    width: int = 480,
    audio_indices: list[int] | None = None,
    embed_cues: list[Cue] | None = None,
    audio_codec: str | None = None,
    default_sub_track: int | None = None,
    video_encoder: str = "libx264",
    vaapi_device: str | None = None,
    aux_audio: str | None = None,
    burn_cues: list[Cue] | None = None,
    burn_style: BurnStyle | None = None,
    crop: Crop | None = None,
    resolution: str | None = None,
    quality: str | None = None,
) -> Path:
    """Cut `source` between `rng.start` and `rng.end` into the chosen `kind`.

    With `lossless=True` (default) audio/video are stream-copied (no quality
    loss); GIF is always re-encoded. `audio_indices` selects which audio streams
    (by a:N index) to keep; None keeps them all. `embed_cues`, when given for a
    lossless video clip, are rendered to a clip-aligned SRT and muxed in (in
    addition to any embedded subtitle tracks the source already has).

    `burn_cues` (a re-encoded video clip only) are drawn into the picture, at their times
    in the source: those inside the cut, in one plain style (:func:`render_clip_ass`),
    whose size and place `burn_style` sets.
    Everything else about the clip is as without them. Needs an ffmpeg with libass.

    `crop` (a re-encoded video clip or a GIF) keeps just that part of the picture, with even
    sides; burned-in lines are laid out inside it. A source with no video fails.

    `resolution` and `quality` (a re-encoded video clip only; the names in
    :mod:`quipclipper.encode`) make the picture smaller, never larger, and the encoding
    tighter or finer. Without them, or with ``original`` and ``balanced``, the command is the
    same as ever. :func:`quipclipper.estimate.estimate_clip` says about how large the clip
    will be.

    `audio_codec` (``"wav"`` or ``"flac"``, audio kind only) overrides copy/encode
    mode with a **full-mix lossless re-encode**: one audio stream is decoded and
    written with every channel kept (a 5.1 source → a 5.1 WAV/FLAC), to a single
    file. This differs from passthrough (`lossless=True`, original codec) and from
    `split_audio_channels` (one file per channel group). Returns the path written.
    Requires ffmpeg.

    `source` may also be an **http(s) URL** (e.g. a resolved YouTube stream):
    ffmpeg reads it over the network, with `aux_audio` optionally supplying a
    separate audio stream URL (a DASH video+audio pair) mapped alongside. URL
    sources skip the local existence check and require an explicit `out`.
    """
    is_url = _is_url(source)
    if not is_url:
        source = Path(source)
    if kind not in ("audio", "video", "gif"):
        raise ValueError(f"kind must be audio, video, or gif, got {kind!r}")
    if audio_codec is not None and audio_codec not in FULLMIX_AUDIO:
        raise ValueError(f"audio_codec must be one of {sorted(FULLMIX_AUDIO)}, got {audio_codec!r}")
    if burn_cues is not None and (kind != "video" or lossless):
        raise ValueError("burn_cues needs a re-encoded video clip (kind='video', lossless=False)")
    if crop is not None and kind != "gif" and (kind != "video" or lossless):
        raise ValueError("crop needs a GIF or a re-encoded video clip (kind='video', lossless=False)")
    check_encode(resolution, quality)
    if asks_encode(resolution, quality) and (kind != "video" or lossless):
        raise ValueError("resolution and quality need a re-encoded video clip "
                         "(kind='video', lossless=False)")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found on PATH. Install ffmpeg to cut clips.")
    if is_url:
        if out is None:
            raise ValueError("out is required when cutting from a URL source.")
    elif not source.exists():
        raise RuntimeError(f"Video file not found: {source}")

    crop_chain, frame = plan_crop(source, crop) if crop is not None else (None, None)
    scale = None
    if asks_encode(resolution, None):
        scale, frame = plan_scale(source, resolution, frame)

    if out is None:
        if kind == "audio" and audio_codec is not None:
            ext = FULLMIX_AUDIO[audio_codec][1]
        else:
            codecs = None
            if lossless and kind == "audio":
                codecs = probe_audio_streams(source)
                if audio_indices:  # name by the codecs of the selected streams only
                    codecs = [codecs[i] for i in audio_indices if i < len(codecs)]
            ext = output_extension(kind, lossless=lossless, audio_codecs=codecs)
        out = source.with_name(f"{source.stem}_{_timestamp_slug(rng.start)}.{ext}")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)

    # Render a clip-aligned sidecar SRT if asked to embed cues into a video clip.
    # Generate it relative to rng.start (the -ss seek point): the muxer applies
    # the same -avoid_negative_ts make_zero shift to the subtitle as to the
    # video, so the keyframe lead-in cancels out and the two stay in sync.
    embed_subs: Path | None = None
    if kind == "video" and lossless and embed_cues:
        srt = render_clip_srt(embed_cues, window_start=rng.start, window_end=rng.end)
        if srt.strip():
            tmp = tempfile.NamedTemporaryFile("w", suffix=".srt", delete=False, encoding="utf-8")
            tmp.write(srt)
            tmp.close()
            embed_subs = Path(tmp.name)

    # For the default-subtitle flag (B17c) count the output subtitle streams:
    # the source's embedded subtitles plus the muxed sidecar, if any. URL
    # sources skip the probe (slow over the network, and stream URLs carry no
    # embedded subtitles) — their only possible subtitle stream is the muxed
    # sidecar, so the default flag still applies to it.
    sub_count = 0
    if kind == "video" and lossless and default_sub_track is not None:
        if is_url:
            sub_count = 1 if embed_subs is not None else 0
        else:
            sub_count = len(_probe_streams(source, "s", fields="codec_type"))
            if embed_subs is not None:
                sub_count += 1

    # A re-encoded cut starts on the sample (see _ffmpeg_args): it needs the sample rate
    # of each audio stream it keeps. Local files only: a URL probe is slow, and a
    # DASH pair's audio is a second input already.
    audio_rates = None
    if (not is_url and aux_audio is None and kind != "gif"
            and (not lossless or audio_codec is not None)):
        audio_rates = _kept_audio_rates(source, kind, audio_indices, audio_codec)

    burn_file: Path | None = None
    burn_filter = None
    if burn_cues:
        frame = frame or _shown_frame(source)
        ass = render_clip_ass(burn_cues, window_start=rng.start, window_end=rng.end, frame=frame,
                              look=burn_style or BurnStyle())
        if ass is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".ass", delete=False,
                                             encoding="utf-8") as tmp:
                tmp.write(ass)
            burn_file = Path(tmp.name)
            burn_filter = _ass_filter(burn_file, frame)

    def build(enc: str, dev: str | None) -> list[str]:
        return _ffmpeg_args(
            source=source, rng=rng, kind=kind, out=out, lossless=lossless, fps=fps,
            width=width, audio_indices=audio_indices, embed_subs=embed_subs,
            audio_codec=audio_codec,
            default_sub_index=default_sub_track, sub_count=sub_count,
            video_encoder=enc, vaapi_device=dev, aux_audio=aux_audio,
            audio_rates=audio_rates, burn_filter=burn_filter, crop=crop_chain,
            scale=scale, quality=quality,
        )
    try:
        try:
            proc = subprocess.run(
                build(video_encoder, vaapi_device), capture_output=True, text=True,
                timeout=_CUT_TIMEOUT,
            )
            # A hardware encoder can fail at runtime (driver/permission/unsupported
            # input); fall back to a software (libx264) re-encode so the clip still cuts.
            if proc.returncode != 0 and video_encoder != "libx264":
                proc = subprocess.run(
                    build("libx264", None), capture_output=True, text=True,
                    timeout=_CUT_TIMEOUT,
                )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ffmpeg timed out cutting the clip after {_CUT_TIMEOUT}s.") from exc
        if proc.returncode != 0:
            if burn_filter and "No such filter: 'ass'" in proc.stderr:
                raise RuntimeError("This ffmpeg can't burn subtitles in: it was built without "
                                   "libass. Install one that has it (`ffmpeg -filters` lists "
                                   "`ass`).")
            raise RuntimeError(f"ffmpeg failed:\n{proc.stderr.strip()}")
    finally:
        for tmp_file in (embed_subs, burn_file):
            if tmp_file is not None:
                tmp_file.unlink(missing_ok=True)
    return out


def _kept_audio_rates(source: str | Path, kind: str, audio_indices: list[int] | None,
                      audio_codec: str | None) -> list[int] | None:
    """Sample rates of the audio streams a re-encoded cut keeps, in output order, or None
    when that can't be known (no probe, or an audio cut that leaves ffmpeg to pick one of
    several streams)."""
    try:
        rates = [int(s["sample_rate"]) for s in _probe_streams(source, "a", fields="sample_rate")]
    except (KeyError, ValueError, TypeError):
        return None
    if not rates:
        return None
    if kind == "audio" and audio_codec is not None:
        idx = audio_indices[0] if audio_indices else 0
        return [rates[idx]] if idx < len(rates) else None
    if audio_indices:
        if any(i >= len(rates) for i in audio_indices):
            return None
        return [rates[i] for i in audio_indices]
    if kind == "audio":
        return rates[:1] if len(rates) == 1 else None
    return rates  # video keeps every audio stream


# --- surround channel split --------------------------------------------------


def _split_codec(fmt: str, source: str | Path, audio_index: int) -> tuple[str, str]:
    """Return (ffmpeg encoder, file extension) for a --split-format value."""
    if fmt == "wav":
        return "pcm_s24le", "wav"
    if fmt == "flac":
        return "flac", "flac"
    if fmt == "original":
        codecs = probe_audio_streams(source)
        codec = codecs[audio_index] if audio_index < len(codecs) else ""
        if codec not in ORIGINAL_ENCODER_OK:
            raise RuntimeError(
                f"Cannot re-encode split channels to {codec or 'unknown'!r}; "
                "use --split-format wav or flac instead."
            )
        # opus/vorbis/mp3 need their external encoder (libopus/…); the container
        # extension still follows the source codec name.
        encoder = CODEC_ENCODER.get(codec, codec)
        return encoder, LOSSLESS_AUDIO_EXT.get(codec, FALLBACK_AUDIO_EXT)
    raise ValueError(f"split format must be wav, flac, or original, got {fmt!r}")


def split_audio_channels(
    source: str | Path,
    rng: ClipRange,
    *,
    audio_index: int = 0,
    fmt: str = "wav",
    include_lfe: bool = True,
    categories: list[str] | None = None,
    channel: str | None = None,
    out: str | Path | None = None,
) -> list[Path]:
    """Split one surround audio stream into per-group files for the clip range.

    Produces a stereo file for each L/R pair (front, side, back, ...) and a mono
    file for each standalone channel (centre, LFE — drop LFE with
    `include_lfe=False`). `categories` (a subset of center | front | surround |
    lfe) selects which groups to export; None exports them all (honouring
    `include_lfe`). `channel` (a Channels-picker value, see :func:`select_channels`:
    a group label or one channel such as FL) exports just that selection, as one file
    named after it, and overrides `categories`. This decodes the surround mix (it cannot be a stream copy);
    `fmt` is "wav"/"flac" (lossless, no re-encode of the decoded audio) or
    "original" (re-encode to the source codec). Returns the list of files written.
    """
    source = Path(source)
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found on PATH. Install ffmpeg to split channels.")
    if not source.exists():
        raise RuntimeError(f"Video file not found: {source}")

    channels = probe_channel_layout(source, audio_index)
    if not channels:
        raise RuntimeError(
            f"Could not determine the channel layout of audio stream a:{audio_index}."
        )
    encoder, ext = _split_codec(fmt, source, audio_index)
    if channel and channel != WHOLE:
        chans = select_channels(channels, channel)
        if not chans:
            raise RuntimeError(
                f"Audio stream a:{audio_index} has no channel or group {channel!r} "
                f"(it has {', '.join(channels)})."
            )
        groups = [(channel_slug(channel), chans)]
    elif categories is not None:
        wanted = set(categories)
        groups = [
            g for g in group_channels(channels, include_lfe=True)
            if group_category(g[0]) in wanted
        ]
        if not groups:
            raise RuntimeError("No matching channel groups to export for this audio layout.")
    else:
        groups = group_channels(channels, include_lfe=include_lfe)

    # `out`, when given, is the exact filename prefix (caller already encoded the
    # timestamp etc.); we only append the channel label. When auto-naming, build
    # the prefix from the source stem + timestamp slug.
    if out:
        base = Path(out)
    else:
        base = source.with_name(f"{source.stem}_{_timestamp_slug(rng.start)}")
    base.parent.mkdir(parents=True, exist_ok=True)

    # 5.1 has a single surround pair (side OR back) — label that file "surround".
    # 7.1 has both side and back pairs, so keep them distinct.
    surround_labels = [lbl for lbl, _ in groups if lbl in ("side", "back")]
    rename = {surround_labels[0]: "surround"} if len(surround_labels) == 1 else {}

    # Accurate two-stage seek: fast-seek to just before the start, then trim
    # precisely. Splitting re-encodes anyway, so we can be sample-exact.
    preroll = min(rng.start, 5.0)

    written: list[Path] = []
    for label, chans in groups:
        target = Path(f"{base}_{rename.get(label, label)}.{ext}")
        pan = pan_filter(chans)
        args = [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-ss", f"{rng.start - preroll:.6f}", "-i", _argv_path(source),
            "-ss", f"{preroll:.6f}", "-t", f"{rng.duration:.6f}",
            "-map", f"0:a:{audio_index}",
            "-filter:a", pan, "-c:a", encoder, _argv_path(target),
        ]
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=_CUT_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ffmpeg timed out splitting {label} after {_CUT_TIMEOUT}s.") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg failed splitting {label}:\n{proc.stderr.strip()}")
        written.append(target)
    return written
