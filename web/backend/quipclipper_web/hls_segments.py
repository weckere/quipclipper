"""The player's HLS stream, cut on request from where it is asked to start (D-149).

``GET /api/media/hls`` used to run one ffmpeg from 0:00 into a growing playlist, so a line
43 minutes into a film played only once 43 minutes of it had been transcoded. Now the
playlist is a VOD playlist of the **whole** file, known at once, and every segment is cut
by its own ffmpeg when the player asks for it, as the start links do (D-137,
``start_links``), but with the audio transcoded to AAC and as fragmented MP4 (HEVC on iOS
needs fMP4). A line plays after one segment's cut wherever it is, and so does a seek.

**The grid.** Segments are :data:`STEP` seconds of the file's timeline, laid *through the
start point* (``start_links.boundaries``). With the video copied the start point is the
keyframe at or before the requested time, and segment ``j`` holds ``[cut_j, cut_j+1)``,
``cut`` being the keyframe at or before each grid point; neighbours agree on it, so
nothing plays twice or is skipped. The first segment the player loads begins exactly at
its playlist time, and both players set their clock from it, so the element's time is
the file's time and subtitles need no shift. With the video re-encoded (``venc``) or no
video at all, the cuts are the grid points themselves.

**The audio.** An AAC encoder's first frame is priming, and its last is padded, so
segments encoded on their own would click at every boundary. Each cut decodes from up to
:data:`PAD` seconds earlier and later, at a point on the audio's own frame grid (1024
samples from its first sample), and a ``noise`` bitstream filter drops the encoded
frames outside ``[cut_j, cut_j+1)``. Every segment's frames then fall on one grid, so
they abut exactly, and the frames kept were encoded with the encoder warmed up.

**Timestamps.** ``-copyts`` keeps the file's own times, ``-use_editlist 0`` keeps the
video's presentation times as they are (an edit list moved them ~0.1 s late), and a
constant ``-output_ts_offset`` keeps the first segment's decode times above zero
(``tfdt`` is unsigned). Every segment's ``ftyp``+``moov`` is the same, so the first cut
writes ``init.mp4`` for all of them.
"""

from __future__ import annotations

import json
import math
import re
import struct
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from quipclipper_web import start_links

STEP = 10.0                  # s: nominal segment length
PAD = 1.0                    # s: audio decoded either side of a segment
TS_OFFSET = 10.0             # s: added to every output timestamp (tfdt must stay >= 0)
FRAME = 1024                 # samples in an AAC frame
_EPS = 0.0005                # s: below any frame interval, above ffprobe's rounding
SEGMENT_RE = re.compile(r"^(\d{5})\.m4s$")
INIT = "init.mp4"
MAX_PROCS = 4                # segment cuts running at once, across every stream
PREFETCH = 2                 # segments cut ahead of the one asked for
AAC_RATES = frozenset({8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000,
                       64000, 88200, 96000})
_PROBE_TIMEOUT = 30
_run = subprocess.run        # the tests' seam for ffprobe


class SegmentError(RuntimeError):
    """A segment couldn't be cut (said in words for the reply)."""


@dataclass(frozen=True)
class Plan:
    """What the cuts of one stream need to know: the file, the streams, the grid."""

    path: str
    duration: float          # s
    offset: float            # s: the container's start time
    video: int | None        # absolute index of the video stream (None: audio only)
    video_codec: str
    audio: int | None        # absolute index of the audio stream played
    audio_start: float       # s: the audio stream's first sample (its frame grid)
    rate: int                # Hz: the AAC's sample rate
    venc: int                # 1: re-encode the video to H.264
    hw: bool                 # with VAAPI
    pan: str | None          # a channel subset's pan filter
    start: float             # s from the file's start: the grid goes through here

    @property
    def copy(self) -> bool:
        """Video copied: the cuts follow its keyframes."""
        return self.video is not None and not self.venc

    def bounds(self) -> list[float]:
        return start_links.boundaries(self.start, self.duration, STEP)

    def source(self) -> start_links.Source:
        """The keyframe lookup's view of the file (start_links.Cuts)."""
        return start_links.Source(duration=self.duration, offset=self.offset, maps=(),
                                  key=self.video if self.video is not None else 0)

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> Plan:
        return cls(**json.loads(text))


def probe(path: Path, audio: int | None) -> dict:
    """The file's length, start and streams, for :func:`plan`; SegmentError when
    ffprobe can't read it. ``audio`` is the audio stream's number among the audio
    streams (a:N), 0 when None; one past the last plays no audio, like ``0:a:N?``."""
    try:
        out = _run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration,start_time:stream=index,codec_type,codec_name,sample_rate,"
             "start_time:stream_disposition=attached_pic", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=_PROBE_TIMEOUT)
        info = json.loads(out.stdout or "{}")
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        raise SegmentError("ffprobe couldn't read the file.") from exc
    fmt = info.get("format") or {}
    try:
        duration = float(fmt.get("duration"))
    except (TypeError, ValueError):
        raise SegmentError("The file's length is unknown.") from None
    offset = _float(fmt.get("start_time"), 0.0)
    video, audios = None, []
    for s in info.get("streams") or []:
        idx = s.get("index")
        if not isinstance(idx, int):
            continue
        if (s.get("codec_type") == "video" and video is None
                and not (s.get("disposition") or {}).get("attached_pic")):
            video = s
        elif s.get("codec_type") == "audio":
            audios.append(s)
    pick = audios[audio or 0] if (audio or 0) < len(audios) else None
    if video is None and pick is None:
        raise SegmentError("The file has no video or audio to play.")
    rate = int(_float(pick.get("sample_rate"), 48000)) if pick else 48000
    return {
        "duration": duration, "offset": offset,
        "video": video["index"] if video else None,
        "video_codec": (video.get("codec_name") or "") if video else "",
        "audio": pick["index"] if pick else None,
        "audio_start": _float(pick.get("start_time"), offset) if pick else offset,
        "rate": rate if rate in AAC_RATES else 48000,
    }


def _float(v, default: float) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def plan(path: Path, probed: dict, *, start: float, venc: int, hw: bool,
         pan: str | None, cuts: start_links.Cuts) -> Plan:
    """The stream for ``path`` starting at ``start`` (s): with the video copied, the grid
    goes through the keyframe at or before it. RuntimeError when ffprobe fails."""
    start = min(max(0.0, start), max(0.0, probed["duration"] - _EPS))
    p = Plan(path=str(path), venc=venc, hw=hw, pan=pan, start=0.0, **probed)
    if p.copy and start > 0:
        start = max(0.0, cuts.at(path, p.source(), round(start, 3)) - p.offset)
    return Plan(**{**asdict(p), "start": round(start, 3)})


def playlist(p: Plan, base: str) -> str:
    """The VOD playlist over the whole file, starting at the grid's start point."""
    bounds = p.bounds()
    lens = [bounds[i + 1] - bounds[i] for i in range(len(bounds) - 1)]
    lines = ["#EXTM3U", "#EXT-X-VERSION:7",
             f"#EXT-X-TARGETDURATION:{math.ceil(max(lens, default=STEP))}",
             "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0",
             "#EXT-X-INDEPENDENT-SEGMENTS",
             f"#EXT-X-START:TIME-OFFSET={p.start:.3f},PRECISE=YES",
             f'#EXT-X-MAP:URI="{base}{INIT}"']
    for i, n in enumerate(lens):
        lines += [f"#EXTINF:{n:.3f},", f"{base}{i:05d}.m4s"]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def segment_index(p: Plan, name: str) -> int | None:
    """``NNNNN.m4s`` → its index, None when it isn't one of this stream's."""
    m = SEGMENT_RE.match(name)
    j = int(m.group(1)) if m else -1
    return j if 0 <= j < len(p.bounds()) - 1 else None


def cut_points(p: Plan, cuts: start_links.Cuts, j: int) -> tuple[float, float | None]:
    """Segment ``j``'s ``(c0, c1)`` in the file's own time; ``c1`` None: to the end.
    RuntimeError when the keyframes can't be read."""
    bounds = p.bounds()
    if p.copy:
        return cuts.segment(Path(p.path), p.source(), bounds, j)
    c0 = p.offset + bounds[j]
    c1 = None if j + 2 >= len(bounds) else p.offset + bounds[j + 1]
    return c0, c1


def segment_command(p: Plan, c0: float, c1: float | None, vaapi_device: str) -> list[str]:
    """ffmpeg writing ``[c0, c1)`` (the file's own time) as fragmented MP4 to stdout."""
    # Decode from a point on the audio's frame grid PAD before c0 (never before its start),
    # so every segment's AAC frames fall on one grid and the priming frame is dropped.
    a0 = p.audio_start + math.floor((c0 - PAD - p.audio_start) * p.rate / FRAME) * FRAME / p.rate
    a0 = max(a0, p.audio_start, p.offset)
    seek = min(a0, c0) - p.offset
    cmd = ["ffmpeg", "-nostdin", "-v", "error"]
    if p.hw:
        cmd += ["-vaapi_device", vaapi_device]
    cmd += ["-copyts"]
    if seek > _EPS:
        cmd += ["-ss", f"{seek:.6f}"]
    if c1 is not None:
        cmd += ["-to", f"{c1 - p.offset + PAD:.6f}"]
    cmd += ["-i", p.path]
    keep = f"lt(pts*tb\\,{c0 - _EPS:.6f})" + (
        f"+gte(pts*tb\\,{c1 - _EPS:.6f})" if c1 is not None else "")
    drop = f"noise=drop={keep}"
    if p.video is not None:
        cmd += ["-map", f"0:{p.video}"]
    if p.audio is not None:
        cmd += ["-map", f"0:{p.audio}"]
    if p.video is not None:
        if p.venc:
            trim = f"trim=start={c0:.6f}" + (f":end={c1:.6f}" if c1 is not None else "")
            cmd += (["-vf", f"{trim},format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "24"]
                    if p.hw else
                    ["-vf", trim, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23"])
        else:
            cmd += ["-c:v", "copy", "-bsf:v", drop]
            if p.video_codec == "hevc":
                cmd += ["-tag:v", "hvc1"]   # what Safari plays HEVC as
    if p.audio is not None:
        if p.pan:
            cmd += ["-filter:a", p.pan]
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", str(p.rate)]
        if not p.pan:   # the pan filter already sets the output layout
            cmd += ["-ac", "2"]
        cmd += ["-bsf:a", drop]
    cmd += ["-avoid_negative_ts", "disabled", "-use_editlist", "0",
            "-output_ts_offset", f"{TS_OFFSET:g}",
            "-movflags", "+frag_keyframe+empty_moov+default_base_moof+frag_discont",
            "-f", "mp4", "pipe:1"]
    return cmd


def first_fragment(f) -> int:
    """The offset of the first ``moof`` box in an fMP4 file object: what comes before it is
    the init segment. SegmentError when there is none (nothing was cut)."""
    pos = 0
    while True:
        f.seek(pos)
        head = f.read(16)
        if len(head) < 8:
            raise SegmentError("ffmpeg wrote no media for this segment.")
        size, kind = struct.unpack(">I4s", head[:8])
        if size == 1 and len(head) >= 16:
            size = struct.unpack(">Q", head[8:16])[0]
        if kind == b"moof":
            return pos
        if size < 8:
            raise SegmentError("ffmpeg wrote an unreadable segment.")
        pos += size
