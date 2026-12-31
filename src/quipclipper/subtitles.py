"""Load subtitle cues from files or embedded video tracks."""

from __future__ import annotations

import json
import os
import re
import shutil
import contextlib
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pysubs2
from pysubs2.exceptions import Pysubs2Error

from collections import Counter

from quipclipper import idle
from quipclipper.languages import lang_matches, region_gap
from quipclipper.models import Cue, Match, format_timestamp

# Subtitle/transcript extensions we look for next to a media file, in priority
# order. ``.json`` covers Podcast Namespace / Whisper-style transcripts (common
# for podcasts and audiobooks) — see ``_load_json_cues``; it sits last so a real
# subtitle format wins when both are present.
SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub", ".json")
VIDEO_EXTS = (".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".ts")
# Audio-only containers (podcasts, audiobooks). Clippable when a sidecar
# transcript sits next to them — there's nothing to extract embedded subs from.
AUDIO_EXTS = (".mp3", ".m4a", ".m4b", ".aac", ".flac", ".opus", ".ogg", ".oga",
              ".wav", ".aiff", ".aif", ".wma")

# Strip SubRip/ASS inline markup like <i>, {\an8}, etc.
_TAG_RE = re.compile(r"<[^>]+>|\{[^}]*\}")

# Timeout (seconds) for the short ffprobe metadata reads here; a wedged probe
# shouldn't hang the caller forever. Extraction re-uses the generous cutting
# timeout since it can transcode a whole track's worth of subtitles.
_PROBE_TIMEOUT = 60
_EXTRACT_TIMEOUT = 3600


# A thread inside at_idle_priority() runs its ffprobe/ffmpeg through quipclipper.idle.
_idle = threading.local()


class Cancelled(Exception):
    """An idle-priority extraction was stopped by its ``cancelled`` check. Not a
    RuntimeError, so no caller mistakes it for a file with no subtitles."""


@contextlib.contextmanager
def at_idle_priority(cancelled: Callable[[], bool] | None = None) -> Iterator[None]:
    """Run every ffprobe and ffmpeg this thread starts meanwhile at idle CPU and I/O
    priority (:mod:`quipclipper.idle`), and kill the one in flight when ``cancelled()``
    turns true (it raises :class:`Cancelled`). For background work such as the library
    index (M20), which must never slow a player down. Give it absolute paths: the
    children run in a private empty folder (``python -m`` puts the working directory
    first on the import path)."""
    prev = getattr(_idle, "cancelled", None), getattr(_idle, "on", False)
    _idle.on, _idle.cancelled = True, cancelled
    try:
        yield
    finally:
        _idle.cancelled, _idle.on = prev


_IDLE_CWD: list[str] = []


def _idle_cwd() -> str:
    """An empty folder only this process can write, for the idle children to run in:
    ``python -m`` puts the working directory first on their import path, so the shared
    temp folder would let any local user plant a ``quipclipper`` there."""
    if not _IDLE_CWD or not os.path.isdir(_IDLE_CWD[0]):
        _IDLE_CWD[:] = [tempfile.mkdtemp(prefix="qc-idle-")]
    return _IDLE_CWD[0]


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess:
    """``subprocess.run(cmd)`` capturing text output, through quipclipper.idle inside
    :func:`at_idle_priority`. Raises ``subprocess.TimeoutExpired`` after ``timeout``, and
    at idle priority :class:`quipclipper.idle.Terminated` for a command told to stop."""
    if not getattr(_idle, "on", False):
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    cancelled = _idle.cancelled
    proc = subprocess.Popen(idle.wrap(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=idle.child_env(), cwd=_idle_cwd(),
                            start_new_session=True)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.5)
                if idle.terminated(cmd[0], proc.returncode):
                    raise idle.Terminated(Path(cmd[0]).name)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                if cancelled is not None and cancelled():
                    raise Cancelled() from None
                if time.monotonic() > deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout) from None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def _argv_path(p: str | Path) -> str:
    """Stringify a path for an ffmpeg/ffprobe/mkvmerge argv slot, guarding a
    leading dash. A relative filename that starts with ``-`` (e.g. ``-weird.mkv``)
    would be parsed as an option, so prefix ``./``. Absolute paths are left as-is
    (they already start with ``/``), keeping user-facing output names relative."""
    s = str(p)
    if s.startswith("-"):
        return "./" + s
    return s


def _clean(text: str) -> str:
    text = text.replace(r"\N", " ").replace(r"\n", " ").replace("\n", " ")
    text = _TAG_RE.sub("", text)
    return " ".join(text.split())


# --- speaker attribution -----------------------------------------------------
# WebVTT voice tag: <v Chris> / <v.loud Chris Fisher>. pysubs2 strips these when
# it loads a VTT, so we recover the speaker from the raw file.
_VOICE_RE = re.compile(r"<v(?:\.[^\s>]+)?\s+([^>]+?)\s*>", re.IGNORECASE)
_CUE_TIMING_RE = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3})\s*-->")
# A leading "Name:" / "First Last:" / "NARRATOR:" speaker prefix (1–3 words).
_SPEAKER_PREFIX_RE = re.compile(r"^([A-Za-z][\w.'\-]*(?: [A-Za-z][\w.'\-]*){0,2}):\s+(?=\S)")


def _norm_ts(s: str) -> str:
    """Normalize a cue timestamp string to the canonical HH:MM:SS.mmm key."""
    sec = _coerce_seconds(s)
    return format_timestamp(sec) if sec is not None else s


def _vtt_voice_speakers(path: Path) -> dict[str, list[str | None]]:
    """Map each VTT cue's start time (HH:MM:SS.mmm) to its ``<v Name>`` speakers.

    pysubs2 discards voice tags, so we scan the raw file: the first text line
    after a ``-->`` timing line carries the voice tag, if any. Two cues can share
    a start timestamp, so each key holds a *list* of speakers in file order (one
    entry per cue, None when a cue has no voice tag); the loader consumes them
    positionally so same-start cues don't collide."""
    speakers: dict[str, list[str | None]] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return speakers
    start: str | None = None
    for line in text.splitlines():
        m = _CUE_TIMING_RE.match(line)
        if m:
            start = _norm_ts(m.group(1))
        elif start is not None and line.strip():
            vm = _VOICE_RE.match(line.strip())
            speakers.setdefault(start, []).append(vm.group(1).strip() if vm else None)
            start = None  # only the first text line of a cue carries the tag
    return speakers


def _apply_speaker_prefixes(cues: list[Cue]) -> list[Cue]:
    """Move a recurring ``Name:`` prefix off cue text into ``Cue.speaker``.

    Only names that recur (≥2 cues) or are ALL-CAPS are trusted, so a one-off
    sentence like "Wait: I can explain." in ordinary dialogue isn't mistaken for
    a speaker label. Cues that already have a speaker are left untouched."""
    counts: Counter[str] = Counter()
    parsed: list[tuple[Cue, str | None, str]] = []
    for c in cues:
        name, rest = None, c.text
        if not c.speaker:
            m = _SPEAKER_PREFIX_RE.match(c.text)
            if m:
                name = m.group(1).strip()
                rest = c.text[m.end():].strip()
                counts[name] += 1
        parsed.append((c, name, rest))
    trusted = {n for n, k in counts.items() if k >= 2 or n.isupper()}
    out: list[Cue] = []
    for c, name, rest in parsed:
        if name and rest and name in trusted:
            out.append(Cue(c.index, c.start, c.end, rest, speaker=name))
        else:
            out.append(c)
    return out


def _coerce_seconds(v) -> float | None:
    """A time value as seconds: a number (already seconds) or an
    ``HH:MM:SS(.mmm)`` / ``MM:SS`` / ``SS`` string. None if unparseable."""
    if isinstance(v, bool):  # bool is an int subclass — reject it explicitly
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        v = v.strip().replace(",", ".")
        if not v:
            return None
        try:
            sec = 0.0
            for part in v.split(":"):
                sec = sec * 60 + float(part)
            return sec
        except ValueError:
            return None
    return None


def _first_seconds(seg: dict, keys: tuple[str, ...]) -> float | None:
    for k in keys:
        if seg.get(k) is not None:
            s = _coerce_seconds(seg[k])
            if s is not None:
                return s
    return None


def _json_segments(data):
    """Find the segment list in a parsed JSON transcript. Accepts a bare list, or
    an object keyed by ``segments`` (Podcast Namespace / Whisper), ``transcription``
    (whisper.cpp), ``results``, or ``cues``."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("segments", "transcription", "results", "cues"):
            seg = data.get(key)
            if isinstance(seg, list):
                return seg
    return None


def _load_json_cues(path: Path) -> list[Cue]:
    """Parse a JSON transcript into Cue objects.

    Tolerant of the common podcast/transcription shapes:
    - **Podcast Namespace** (``application/json``): ``segments[].startTime/endTime``
      (seconds) + ``body``.
    - **Whisper**: ``segments[].start/end`` (seconds) + ``text``.
    - **whisper.cpp**: ``transcription[].offsets.from/to`` (milliseconds) + ``text``.
    Times may also be ``HH:MM:SS.mmm`` strings. Raises ValueError (the type callers
    already handle) when the file isn't a recognizable transcript."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        raise ValueError(f"Could not parse JSON transcript {path.name}: {exc}") from exc
    segments = _json_segments(data)
    if segments is None:
        raise ValueError(
            f"Unrecognized JSON transcript {path.name}: expected a list of segments, "
            f"or an object with a 'segments' array (Podcast Namespace / Whisper style)."
        )
    cues: list[Cue] = []
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        text = _clean(str(seg.get("body") or seg.get("text") or seg.get("transcript") or ""))
        if not text:
            continue
        start = _first_seconds(seg, ("startTime", "start", "begin"))
        end = _first_seconds(seg, ("endTime", "end", "stop"))
        # whisper.cpp puts millisecond offsets under "offsets": {"from", "to"}.
        off = seg.get("offsets")
        if start is None and isinstance(off, dict):
            fr, to = off.get("from"), off.get("to")
            if isinstance(fr, (int, float)) and not isinstance(fr, bool):
                start = float(fr) / 1000.0
            if isinstance(to, (int, float)) and not isinstance(to, bool):
                end = float(to) / 1000.0
        if start is None:
            continue
        if end is None or end < start:
            end = start
        spk = seg.get("speaker")
        spk = str(spk).strip() if spk not in (None, "") else None
        cues.append(Cue(index=len(cues), start=start, end=end, text=text, speaker=spk))
    if not cues:
        raise ValueError(f"No usable cues in JSON transcript {path.name}.")
    # Pick up a "Name:" prefix when there's no explicit speaker field.
    cues = _apply_speaker_prefixes(cues)
    cues.sort(key=lambda c: c.start)
    return [Cue(i, c.start, c.end, c.text, c.speaker) for i, c in enumerate(cues)]


# The pysubs2 format a sidecar's extension names, for when autodetection is ambiguous
# (an SRT whose first lines also fit TMP's "0:00:01:" pattern).
_SUFFIX_FORMATS = {".srt": "srt", ".vtt": "vtt", ".ass": "ass", ".ssa": "ssa"}


def _pysubs2_load(path: Path, encoding: str, fps: float | None):
    extra = {"fps": fps} if fps else {}
    try:
        return pysubs2.load(str(path), encoding=encoding, **extra)
    except Pysubs2Error as exc:
        fmt = _SUFFIX_FORMATS.get(path.suffix.lower())
        if fmt is None or "Multiple suitable formats" not in str(exc):
            raise
        return pysubs2.load(str(path), encoding=encoding, format_=fmt, **extra)


def _text_encoding(path: Path) -> str:
    """UTF-16 when the file starts with its byte-order mark (Windows tools still save
    .srt that way), else UTF-8."""
    try:
        with path.open("rb") as f:
            head = f.read(2)
    except OSError:
        return "utf-8"
    return "utf-16" if head in (b"\xff\xfe", b"\xfe\xff") else "utf-8"


def load_subtitles(path: str | Path, video: str | Path | None = None) -> list[Cue]:
    """Parse a subtitle/transcript file into a list of Cue objects (text cleaned
    of markup). ``.json`` is parsed as a transcript (see ``_load_json_cues``);
    everything else goes through pysubs2 (srt/vtt/ass/ssa/sub). ``video``, the file
    the subtitles belong to, gives a frame-based MicroDVD .sub its frame rate when
    the .sub doesn't say."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Subtitle file not found: {path}")
    if path.suffix.lower() == ".json":
        return _load_json_cues(path)
    fps = None
    for attempt in range(2):
        try:
            subs = _load_text_subs(path, fps)
            break
        except ValueError as exc:
            if (attempt or video is None
                    or "Framerate was not specified" not in str(exc)):
                raise
            fps = _video_frame_rate(video)
            if fps is None:
                raise
    return _cues_from(path, subs)


def _video_frame_rate(video: str | Path) -> float | None:
    try:
        return next((s.frame_rate for s in list_streams(video)
                     if s.kind == "video" and s.frame_rate), None)
    except (OSError, RuntimeError):
        return None


def _load_text_subs(path: Path, fps: float | None):
    try:
        subs = _pysubs2_load(path, _text_encoding(path), fps)
    except UnicodeDecodeError:
        # pysubs2.load assumes UTF-8; a cp1252/latin-1 .srt (still very common)
        # raises here. Retry decoding as latin-1, which maps every byte, so any
        # single-byte legacy encoding at least loads (mojibake beats a crash).
        try:
            subs = _pysubs2_load(path, "latin-1", fps)
        except (Pysubs2Error, UnicodeDecodeError) as exc:
            raise ValueError(f"Could not parse subtitle file {path.name}: {exc}") from exc
    except Pysubs2Error as exc:
        # An empty or non-text subtitle (e.g. an image/PGS track ffmpeg wrote out
        # as an empty SRT, or a malformed/garbage file) can't be format-detected
        # or decoded. Normalize to ValueError — the single exception type callers
        # already handle (folder search skips the file; /api/search → 409) — so
        # one unparseable file doesn't surface as a 500.
        raise ValueError(f"Could not parse subtitle file {path.name}: {exc}") from exc
    return subs


def _cues_from(path: Path, subs) -> list[Cue]:
    # WebVTT voice tags (<v Name>) are stripped by pysubs2 — recover them from
    # the raw file, keyed by cue start time (a list per start, in file order, so
    # two cues sharing a start don't collide).
    voice = _vtt_voice_speakers(path) if path.suffix.lower() == ".vtt" else {}
    cues: list[Cue] = []
    for i, line in enumerate(subs):
        start = line.start / 1000.0  # pysubs2 stores milliseconds
        # Consume this cue's voice entry positionally, whether or not its text is
        # empty, so same-start cues stay aligned with the raw-file scan order.
        queue = voice.get(format_timestamp(start))
        speaker = queue.pop(0) if queue else None
        text = _clean(line.text)
        if not text:
            continue
        cues.append(
            Cue(
                index=i,
                start=start,
                end=line.end / 1000.0,
                text=text,
                speaker=speaker,
            )
        )
    cues = _apply_speaker_prefixes(cues)
    cues.sort(key=lambda c: c.start)
    # Re-number after sorting so indexes are stable, contiguous positions.
    return [Cue(i, c.start, c.end, c.text, c.speaker) for i, c in enumerate(cues)]


@dataclass(frozen=True)
class SubtitleTrack:
    """A subtitle stream embedded in a video container."""

    index: int  # subtitle-relative index (s:N), matching `quipclipper tracks`
    codec: str
    language: str | None
    title: str | None
    forced: bool = False
    hearing_impaired: bool = False

    def label(self) -> str:
        parts = [f"s:{self.index}", self.codec]
        if self.language:
            parts.append(self.language)
        if self.title:
            parts.append(f"'{self.title}'")
        return " ".join(parts)


def list_embedded_tracks(video_path: str | Path) -> list[SubtitleTrack]:
    """Use ffprobe to enumerate subtitle streams in a video container."""
    video_path = Path(video_path)
    if shutil.which("ffprobe") is None:
        raise RuntimeError("ffprobe not found on PATH. Install ffmpeg to read embedded subtitles.")
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "s",
        "-show_entries",
        "stream=index,codec_name:stream_tags=language,title"
        ":stream_disposition=forced,hearing_impaired",
        "-of", "json", _argv_path(video_path),
    ]
    try:
        out = _run(cmd, _PROBE_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffprobe timed out reading {video_path}.") from exc
    if out.returncode != 0:
        raise RuntimeError(
            f"ffprobe could not read {video_path}:\n{out.stderr.strip()}"
        )
    try:
        streams = json.loads(out.stdout or "{}").get("streams", [])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned unreadable output for {video_path}: {exc}") from exc
    tracks: list[SubtitleTrack] = []
    for rel, s in enumerate(streams):  # rel = subtitle-relative index (s:N)
        tags = s.get("tags", {}) or {}
        disp = s.get("disposition", {}) or {}
        tracks.append(
            SubtitleTrack(
                index=rel,
                codec=s.get("codec_name", "?"),
                language=tags.get("language"),
                title=tags.get("title"),
                forced=bool(disp.get("forced")),
                hearing_impaired=bool(disp.get("hearing_impaired")),
            )
        )
    return tracks


@dataclass(frozen=True)
class StreamInfo:
    """A media stream in a container, with its type-relative (a:N/s:N/v:N) index."""

    kind: str  # "video" | "audio" | "subtitle"
    type_index: int
    codec: str
    language: str | None
    title: str | None
    channels: int | None
    channel_layout: str | None
    forced: bool = False
    hearing_impaired: bool = False
    attached_pic: bool = False  # a still cover-art image (mp3/m4a), not real video
    frame_rate: float | None = None  # video only: frames per second (avg_frame_rate)

    @property
    def selector(self) -> str:
        return {"video": "v", "audio": "a", "subtitle": "s"}.get(self.kind, "?") + f":{self.type_index}"

    def label(self) -> str:
        parts = [self.selector, self.codec]
        if self.channel_layout:
            parts.append(self.channel_layout)
        elif self.channels:
            parts.append(f"{self.channels}ch")
        if self.language and self.language not in ("und", ""):
            parts.append(self.language)
        if self.title:
            parts.append(f"'{self.title}'")
        return "  ".join(parts)


def list_streams(video_path: str | Path) -> list[StreamInfo]:
    """List all video/audio/subtitle streams with their per-type index."""
    video_path = Path(video_path)
    if shutil.which("ffprobe") is None:
        raise RuntimeError("ffprobe not found on PATH. Install ffmpeg to inspect streams.")
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries",
        "stream=codec_type,codec_name,channels,channel_layout,avg_frame_rate"
        ":stream_tags=language,title"
        ":stream_disposition=forced,hearing_impaired,attached_pic",
        "-of", "json", _argv_path(video_path),
    ]
    try:
        out = _run(cmd, _PROBE_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffprobe timed out reading {video_path}.") from exc
    if out.returncode != 0:
        raise RuntimeError(
            f"ffprobe could not read {video_path}:\n{out.stderr.strip()}"
        )
    try:
        streams = json.loads(out.stdout or "{}").get("streams", [])
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned unreadable output for {video_path}: {exc}") from exc
    counts: dict[str, int] = {}
    infos: list[StreamInfo] = []
    for s in streams:
        kind = s.get("codec_type", "")
        if kind not in ("video", "audio", "subtitle"):
            continue
        tags = s.get("tags", {}) or {}
        disp = s.get("disposition", {}) or {}
        idx = counts.get(kind, 0)
        counts[kind] = idx + 1
        infos.append(
            StreamInfo(
                kind=kind,
                type_index=idx,
                codec=s.get("codec_name", "?"),
                language=tags.get("language"),
                title=tags.get("title"),
                channels=s.get("channels"),
                channel_layout=s.get("channel_layout"),
                forced=bool(disp.get("forced")),
                hearing_impaired=bool(disp.get("hearing_impaired")),
                attached_pic=bool(disp.get("attached_pic")),
                frame_rate=_frame_rate(s.get("avg_frame_rate")) if kind == "video" else None,
            )
        )
    return infos


def _frame_rate(value: str | None) -> float | None:
    """ffprobe's ``avg_frame_rate`` ("24000/1001") as a float, or None for "0/0"."""
    try:
        num, _, den = (value or "").partition("/")
        rate = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return round(rate, 3) if rate > 0 else None


def extract_embedded(video_path: str | Path, stream_index: int) -> list[Cue]:
    """Extract one embedded subtitle stream to a temp .srt and parse it."""
    video_path = Path(video_path)
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg not found on PATH. Install ffmpeg to extract embedded subtitles.")
    # Bounds-check the requested track first, so an out-of-range --track reports
    # "track doesn't exist" rather than the generic "image subtitles" message
    # (every ffmpeg -map failure otherwise looked like an unsupported codec).
    n_tracks = len(list_embedded_tracks(video_path))
    if not 0 <= stream_index < n_tracks:
        raise RuntimeError(
            f"Subtitle track s:{stream_index} does not exist — "
            f"{video_path} has {n_tracks} subtitle track(s) (valid s:0–s:{n_tracks - 1})."
            if n_tracks else
            f"Subtitle track s:{stream_index} does not exist — {video_path} has no subtitle tracks."
        )
    with tempfile.NamedTemporaryFile(suffix=".srt", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        cmd = [
            "ffmpeg", "-nostdin", "-y", "-v", "error",
            "-i", _argv_path(video_path),
            "-map", f"0:s:{stream_index}",  # subtitle-relative index (s:N)
            "-f", "srt", _argv_path(tmp_path),
        ]
        try:
            proc = _run(cmd, _EXTRACT_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"ffmpeg timed out extracting subtitle track s:{stream_index}."
            ) from exc
        if proc.returncode != 0:
            raise RuntimeError(
                f"Could not extract subtitle track s:{stream_index} as text — image "
                f"subtitles (e.g. PGS) aren't supported; supply an .srt with --subs."
            )
        if tmp_path.stat().st_size == 0:
            # An empty text track (a "Forced" track with no lines): nothing to say,
            # not a failure, or every library run would read the whole file again.
            return []
        return load_subtitles(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


# A transcript copied into the library (M21) is named <stem>.<lang>.whisper.srt: it is
# machine-made, so it is never picked as a file's subtitles (see quipclipper.transcribe).
SIDECAR_TOKEN = "whisper"


def is_machine_sidecar(path: str | Path, stem: str | None = None) -> bool:
    """True for a machine sidecar: the dotted token right before the extension is
    ``whisper`` (``movie.en.whisper.srt``), or before a number Jellyfin adds when the name
    is taken (``movie.en.whisper.0.srt``). With the media's ``stem``, only tokens after
    it count, so ``The.Whisper.srt`` (the plain sidecar of ``The.Whisper.mkv``) isn't."""
    name = Path(path).name
    if stem is not None:
        if not name.lower().startswith(stem.lower() + "."):
            return False
        name = name[len(stem):]
    tokens = [t.lower() for t in name.split(".")[1:-1] if t]
    if len(tokens) > 1 and tokens[-1].isdigit():
        tokens.pop()
    return bool(tokens) and tokens[-1] == SIDECAR_TOKEN



def _is_vobsub(path: Path) -> bool:
    """True for a VobSub ``.sub``: binary MPEG program stream (pack header
    ``00 00 01 BA``), unlike a MicroDVD ``.sub``, which is text."""
    if path.suffix.lower() != ".sub":
        return False
    try:
        with path.open("rb") as f:
            return f.read(4) == b"\x00\x00\x01\xba"
    except OSError:
        return False


def _sidecar_candidates(video_path: Path, siblings: list[Path] | None = None) -> list[Path]:
    """All sidecar subtitle/transcript files for a video: ``<stem>.<…>.<ext>``.

    Matched by a literal ``<stem>.`` filename prefix — deliberately NOT ``glob``:
    media filenames routinely carry glob metacharacters (``Movie (2021) [1080p].mkv``,
    ``Show S01E01 [BluRay-x265].mkv``), and ``glob(f"{stem}.*")`` would read the ``[…]``
    as a character class (and ``*``/``?`` as wildcards), silently matching *nothing* and
    dropping every sidecar — bare ``.srt`` and language-suffixed ``.en.srt``/``.hi.en.srt``
    alike. The trailing dot is still required, so a sibling ``movie2.srt`` isn't picked up
    for ``movie``; yt-dlp's ``*.info.json`` and Audible downloads' ``*.metadata.json``
    metadata are skipped. ``siblings`` is the
    folder's listing when the caller already has it (a listing that checks every file)."""
    prefix = (video_path.stem + ".").lower()
    if siblings is None:
        try:
            siblings = list(video_path.parent.iterdir())
        except OSError:
            return []
    return [
        p
        for p in siblings
        # Case-insensitive prefix match, consistent with _sidecar_tags (which
        # lowercases before comparing the stem), so ``Movie.EN.SRT`` matches
        # ``movie.mkv`` on case-preserving filesystems.
        if p.name.lower().startswith(prefix)
        and p.suffix.lower() in SUBTITLE_EXTS
        and not p.name.lower().endswith((".info.json", ".metadata.json"))
        # A DVD VobSub .sub is images (its .idx beside it), not a MicroDVD text file.
        and not _is_vobsub(p)
        # A machine transcript copied into the library is not the file's subtitles.
        and not is_machine_sidecar(p, video_path.stem)
    ]


def _sidecar_tags(stem: str, sidecar: Path) -> tuple[str | None, bool, bool, str]:
    """Parse language + flags from the dotted tokens between a video's stem and the
    subtitle extension — e.g. ``movie.hi.en.srt`` → ("en", forced=False, hi=True).

    Returns (language, forced, hearing_impaired, joined_tokens). ``forced``/``sdh``/
    ``cc`` are flags; ``hi`` is hearing-impaired only alongside another language
    token (``.hi.en``), else it's the Hindi code (``.hi``). The language is the
    first 2–3 letter code, else the first non-flag token."""
    mid = sidecar.stem
    if mid.lower().startswith(stem.lower()):
        mid = mid[len(stem):]
    tokens = [t.lower() for t in mid.split(".") if t]
    forced = "forced" in tokens
    hi = any(t in {"sdh", "cc"} for t in tokens)
    lang_tokens = [t for t in tokens if t not in {"forced", "sdh", "cc"}]
    if "hi" in lang_tokens and len(lang_tokens) > 1:
        hi = True
        lang_tokens = [t for t in lang_tokens if t != "hi"]
    codes = [t for t in lang_tokens if t.isalpha() and 2 <= len(t) <= 3]
    lang = codes[0] if codes else (lang_tokens[0] if lang_tokens else None)
    return lang, forced, hi, " ".join(tokens)


def sidecar_language(video_path: str | Path, sidecar: str | Path) -> str | None:
    """The language a sidecar's name gives (``movie.hi.en.srt`` → ``en``), or None."""
    return _sidecar_tags(Path(video_path).stem, Path(sidecar))[0]


def find_sidecar(video_path: str | Path, langs=None, siblings: list[Path] | None = None) -> Path | None:
    """Find the best sidecar subtitle/transcript next to a video (same stem).

    When several exist (e.g. ``movie.en.srt`` + ``movie.hi.en.srt`` +
    ``movie.de.srt``), the language + HI/forced/commentary flags are parsed from
    each filename and scored with the same :func:`best_track` logic used for
    embedded tracks, so the configured ``langs`` preference wins and HI/forced/
    commentary are deprioritised. Ties break by extension priority
    (``SUBTITLE_EXTS`` order), then alphabetically. Pass ``siblings`` (the folder's
    listing) to skip listing the folder again."""
    video_path = Path(video_path)
    candidates = _sidecar_candidates(video_path, siblings)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    langs_t = normalize_langs(langs)

    def rank(p: Path) -> tuple[int, int, str]:
        lang, forced, hi, title = _sidecar_tags(video_path.stem, p)
        track = SubtitleTrack(0, "subrip", lang, title, forced, hi)
        return (-_track_score(track, langs_t), SUBTITLE_EXTS.index(p.suffix.lower()), p.name.lower())

    return min(candidates, key=rank)


_SDH_RE = re.compile(r"sdh|hearing|impaired|\bcc\b", re.IGNORECASE)
_FORCED_RE = re.compile(r"forced", re.IGNORECASE)
# Commentary subtitles transcribe a commentary track, not the film's dialogue, so
# they must never be the default (e.g. Apollo 13 ships a "Commentary" eng SRT
# alongside the main eng SRT).
_COMMENTARY_RE = re.compile(r"comment", re.IGNORECASE)

# Bitmap subtitle codecs — these are images, not text, so they can't be
# extracted to SRT/VTT, searched, or shown in the browser player. The engine
# only handles text subtitles; image tracks are deprioritised in auto-select
# and filtered out of the web picker.
IMAGE_SUBTITLE_CODECS = frozenset({
    "hdmv_pgs_subtitle", "pgssub", "dvd_subtitle", "dvdsub",
    "dvb_subtitle", "dvbsub", "xsub",
})


_UNNAMED_CODECS = frozenset({"?", "unknown"})


def is_text_subtitle(t) -> bool:
    """True when a track is a text subtitle (extractable to SRT/VTT). A track ffprobe
    can't name (no ``codec_name``, read as ``?``; ``unknown`` in its plain output: e.g.
    iTunes closed captions) can't be extracted either, so it doesn't count as text."""
    codec = (getattr(t, "codec", "") or "").lower()
    return codec not in IMAGE_SUBTITLE_CODECS and codec not in _UNNAMED_CODECS


# Default subtitle-language preference for auto-selection (B14). "en" matches
# en/eng/en-US (languages.lang_matches). Configurable per call (web:
# QC_SUBTITLE_LANGS + per-request).
DEFAULT_SUB_LANGS = ("en",)


def normalize_langs(langs) -> tuple[str, ...]:
    """Normalize a language-preference iterable (or comma string) to lowercase
    tags; empty/None falls back to the English default."""
    if langs is None:
        return DEFAULT_SUB_LANGS
    if isinstance(langs, str):
        langs = langs.split(",")
    out = tuple(s.strip().lower() for s in langs if s and s.strip())
    return out or DEFAULT_SUB_LANGS


# What a preferred language's track loses when only one of the two tags names a region or
# script (pt, pt-BR), and when they name different ones (pt-PT, pt-BR). See region_gap.
_REGION_PENALTY = (0, 5, 40)


def _lang_score(lang: str | None, langs: tuple[str, ...]) -> int:
    """Points for a track's language: 100 for the last preference, 100 more for each before
    it, 0 when it is none of them. Untagged ("", und) counts as the top preference
    (single-language releases). A preference for another region of the language counts only
    when no other one matches, at a penalty smaller than the step to the next language."""
    lang = (lang or "").lower()
    if not lang or lang == "und":
        return len(langs) * 100
    found = [(region_gap(lang, pref), i) for i, pref in enumerate(langs)
             if lang_matches(lang, pref)]
    if not found:
        return 0
    gap, i = next(((g, i) for g, i in found if g < 2), found[0])
    return (len(langs) - i) * 100 - _REGION_PENALTY[gap]


def _track_score(t, langs: tuple[str, ...] = DEFAULT_SUB_LANGS) -> int:
    """Score a subtitle track for dialogue quality, given a language preference.

    Text full dialogue > text SDH > text forced > any image track.  Image
    (PGS/VOBSUB) subtitles can't be turned into searchable/displayable text, so
    they rank below every text track and are only chosen when nothing else
    exists.  Among text tracks: a preferred-language track outranks other
    languages (earlier in ``langs`` ranks higher; untagged counts as the top
    preference), and the region or script asked for ranks above another one; within
    a language, forced (foreign-portion-only, minimal dialogue) ranks below SDH
    ranks below full dialogue, and a commentary track (a transcript of the
    commentary, not the film) ranks below them all.
    """
    if not is_text_subtitle(t):
        return -1000
    title = t.title or ""
    score = _lang_score(getattr(t, "language", None), langs)
    if getattr(t, "forced", False) or _FORCED_RE.search(title):
        score -= 50
    elif getattr(t, "hearing_impaired", False) or _SDH_RE.search(title):
        score -= 10
    # A commentary track isn't the film's dialogue — rank it below every normal
    # text track of the same language, so a plain dialogue track always wins.
    if _COMMENTARY_RE.search(title):
        score -= 60
    return score


def best_track(tracks, langs=None):
    """Pick the best dialogue track from SubtitleTrack or StreamInfo objects.

    This is the single source of truth for auto-selection — the web frontend
    picker, the search/index cache, and clip subtitle embedding all follow it,
    so cached extractions are shared across those paths.  ``langs`` is an ordered
    language preference (default English).  Ties keep the first track (container
    order).  Returns None for an empty list.
    """
    if not tracks:
        return None
    langs = normalize_langs(langs)
    return max(tracks, key=lambda t: _track_score(t, langs))


@dataclass(frozen=True)
class ResolvedSubtitles:
    """Cues plus where they came from.

    `path` is the external subtitle file used (explicit `--subs` or a sidecar),
    or None when the cues were extracted from an embedded track — in which case
    the subtitle is already inside the video and need not be muxed in separately.
    `track` is the embedded track index the cues were extracted from (None when
    they came from an external file), so callers know which track auto-selection
    landed on.
    """

    cues: list[Cue]
    path: Path | None
    track: int | None = None

    @property
    def source(self) -> dict:
        """Where the cues came from, as a search hit's fields (docs/API.md, "Where a line
        came from"): :func:`embedded_source` or :func:`sidecar_source`, else nothing."""
        if self.track is not None:
            return embedded_source(self.track)
        return sidecar_source(self.path) if self.path is not None else {}


def embedded_source(track: int) -> dict:
    """A hit's fields for a line from the embedded track ``s:track``."""
    return {"source": "embedded", "track": track}


def sidecar_source(path: Path) -> dict:
    """A hit's fields for a line from the subtitle file ``path``. A byte of its name that
    isn't UTF-8 becomes ``?``: the name goes into JSON."""
    return {"source": "sidecar", "sidecar": path.name.encode("utf-8", "replace").decode()}


def match_source(match: Match, source: dict) -> dict:
    """The source fields of one search hit: a machine transcript's line says so, any other
    came from ``source``, the subtitles searched."""
    return {"source": "machine"} if match.machine else source


def resolve_subtitles(
    *,
    subs: str | Path | None,
    video: str | Path | None,
    track: int | None = None,
    langs=None,
) -> ResolvedSubtitles:
    """Resolve cues from the best available source, reporting the file used.

    Priority: explicit ``subs`` file > sidecar next to ``video`` > embedded track.
    """
    if subs:
        return ResolvedSubtitles(load_subtitles(subs), Path(subs))
    if not video:
        raise ValueError("Provide either --subs or --video.")
    if not Path(video).exists():
        raise FileNotFoundError(f"Video file not found: {video}")

    # An explicit --track names an embedded stream, so it takes priority over
    # sidecar auto-selection — otherwise the sidecar would silently win and the
    # requested track would be ignored. Sidecars only fill in when no track is set.
    if track is None:
        sidecar = find_sidecar(video, langs)
        if sidecar:
            return ResolvedSubtitles(load_subtitles(sidecar, video), sidecar)

    tracks = list_embedded_tracks(video)
    if not tracks:
        raise FileNotFoundError(
            f"No sidecar subtitle file and no embedded subtitle tracks found for {video}."
        )
    if track is None:
        track = best_track(tracks, langs).index
    return ResolvedSubtitles(extract_embedded(video, track), None, track)
