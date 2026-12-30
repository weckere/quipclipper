"""Machine transcription with whisper.cpp (M21): find what the subtitles left out.

Everything quipclipper searches comes from subtitle cues, so a sung line the
subtitle author skipped, or a file with no subtitles at all, can't be found. This
module runs whisper.cpp's ``whisper-cli`` over a stretch of a file's audio and keeps
what it hears as *machine* cues (``Cue.source == "machine"``), which the web app and
the CLI mix into the script and search, always marked as machine-made.

One primitive does the work: transcribe a time range. The three uses are ranges:
a waveform selection, every gap between a file's subtitle lines (:func:`find_gaps`),
or the whole file. Long ranges run in chunks, so a job reports progress, can be
cancelled between chunks (or mid-chunk, by killing the process) and keeps every
finished chunk.

The audio is decoded with the waveform's anchored seek (:mod:`quipclipper.waveform`),
so a transcript time is a clip time. Every subprocess, ffmpeg included, runs at idle
priority through :mod:`quipclipper.idle`, with at most :data:`MAX_THREADS` threads:
transcription must never slow down playback on a shared host (a whisper run at
normal priority starved on-demand HLS encoding once, 2026-10-21).

Transcripts are stored apart from the media and the subtitle cache, in a
:class:`TranscriptStore` (the web app's state dir, or ``~/.cache/quipclipper``),
keyed on the media file: a new subtitle file doesn't throw away hours of CPU. An
explicit action copies one into the library as a subtitle sidecar named
``<stem>.<lang>.whisper.srt`` (:func:`machine_sidecar_path`), which quipclipper
recognises as machine-made and never picks as a file's subtitles.

The feature turns itself on where whisper.cpp is installed (D-053): ``whisper-cli``
and at least one model file. ``QC_TRANSCRIBE=0`` switches it off and ``=1`` forces it
on (the NixOS module's ``transcribe.enable`` sets it). Off, nothing transcribes, and
stored transcripts and machine sidecars stay out of search and the script
(:func:`enabled`).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from rapidfuzz import fuzz

from quipclipper import idle, waveform
from quipclipper.models import Cue, format_timestamp
from quipclipper.subtitles import SIDECAR_TOKEN, load_subtitles

MACHINE = "machine"
ENGINE = "whisper.cpp"
# The models a run may ask for, by name; the default is small.en (D-037). English-only.
MODELS = ("small.en", "medium.en")
DEFAULT_MODEL = "small.en"
# Never more threads than this, whatever the configuration says (the host is shared).
MAX_THREADS = 3
DEFAULT_THREADS = 2
SAMPLE_RATE = 16000
# Context decoded either side of a chunk (whisper hears a word cut at the edge), and
# the longest stretch handed to one whisper-cli run.
CONTEXT = 2.0
CHUNK = 180.0
# Gaps between subtitle lines shorter than this aren't worth a run.
MIN_GAP = 4.0
# The longest range a request may ask for when the file's length is unknown (a week:
# far past any media, and still only a few thousand chunks).
MAX_SECONDS = 7 * 24 * 3600.0
# Store format version (bump on an incompatible change; older files are then ignored).
STORE_VERSION = 1



# --- configuration ------------------------------------------------------------------

# The switch (D-053, superseding D-040's off-by-default): unset, transcription is on
# exactly where whisper-cli and a model are installed; these values force it either way.
SWITCH = "QC_TRANSCRIBE"
_ON = ("1", "true", "yes", "on")
_OFF = ("0", "false", "no", "off")
OFF_REASON = ("Machine transcription is off here. It turns on where whisper.cpp is "
              "installed: whisper-cli (on PATH, or QC_WHISPER_BIN) and a ggml model file "
              "(QC_WHISPER_MODEL, e.g. ggml-small.en.bin); the NixOS module's "
              f"transcribe.enable does both. {SWITCH}=0 switches it off.")


def switch(env=None) -> bool | None:
    """``QC_TRANSCRIBE``: True forces transcription on, False off, None (unset, or any
    other value) leaves it to whether whisper.cpp is installed."""
    e = os.environ if env is None else env
    v = (e.get(SWITCH) or "").strip().lower()
    return True if v in _ON else False if v in _OFF else None


def enabled(env=None) -> bool:
    """Whether machine transcription is on: the switch, else whether whisper-cli and a
    model are installed (:attr:`WhisperConfig.installed`)."""
    return WhisperConfig.from_env(env).enabled


def _clamp_threads(n: int | str | None) -> int:
    try:
        n = int(n) if n not in (None, "") else DEFAULT_THREADS
    except (TypeError, ValueError):
        n = DEFAULT_THREADS
    return max(1, min(MAX_THREADS, n))


def _models(raw: str | None, default: str | None) -> dict[str, str]:
    """``QC_WHISPER_MODELS`` (``small.en=/path/ggml-small.en.bin,medium.en=/path…``),
    plus ``QC_WHISPER_MODEL`` when that is a path rather than a name."""
    out: dict[str, str] = {}
    for part in (raw or "").split(","):
        name, sep, path = part.partition("=")
        if sep and name.strip() and path.strip():
            out[name.strip()] = path.strip()
    if default and ("/" in default or default.endswith(".bin")):
        name = model_name_from_path(default)
        out.setdefault(name, default)
    return out


def model_name_from_path(path: str) -> str:
    """``…/ggml-small.en.bin`` → ``small.en``."""
    stem = Path(path).name
    stem = re.sub(r"\.bin$", "", stem)
    return re.sub(r"^ggml-", "", stem) or stem


@dataclass(frozen=True)
class WhisperConfig:
    """Where whisper.cpp and its models are. From the environment (the NixOS module
    sets these): ``QC_WHISPER_BIN`` (default ``whisper-cli`` on PATH),
    ``QC_WHISPER_MODELS`` (name=path pairs), ``QC_WHISPER_MODEL`` (the default
    model's name, or a path), ``QC_WHISPER_VAD_MODEL`` (Silero, optional),
    ``QC_WHISPER_THREADS`` (2, at most 3) and ``QC_WHISPER_LANGUAGE`` (en). It is
    ``enabled`` where whisper-cli and a model are installed, unless ``QC_TRANSCRIBE``
    says otherwise (:func:`switch`)."""

    binary: str = "whisper-cli"
    models: dict[str, str] = field(default_factory=dict)
    default_model: str = DEFAULT_MODEL
    vad_model: str | None = None
    threads: int = DEFAULT_THREADS
    language: str = "en"
    enabled: bool = False

    @classmethod
    def from_env(cls, env=None) -> "WhisperConfig":
        e = os.environ if env is None else env
        default = (e.get("QC_WHISPER_MODEL") or "").strip()
        models = _models(e.get("QC_WHISPER_MODELS"), default)
        if default and ("/" in default or default.endswith(".bin")):
            default = model_name_from_path(default)
        if not default or default not in models:
            default = DEFAULT_MODEL if DEFAULT_MODEL in models or not models else next(iter(models))
        cfg = cls(
            binary=(e.get("QC_WHISPER_BIN") or "whisper-cli").strip(),
            models=models,
            default_model=default,
            vad_model=(e.get("QC_WHISPER_VAD_MODEL") or "").strip() or None,
            threads=_clamp_threads(e.get("QC_WHISPER_THREADS")),
            language=(e.get("QC_WHISPER_LANGUAGE") or "en").strip() or "en",
        )
        on = switch(e)
        return replace(cfg, enabled=cfg.installed if on is None else on)

    def binary_path(self) -> str | None:
        return shutil.which(self.binary)

    def model_path(self, name: str | None = None) -> str:
        """The model file for ``name`` (None: the default). Raises ValueError for a model
        this server doesn't have."""
        name = name or self.default_model
        path = self.models.get(name)
        if not path:
            have = ", ".join(sorted(self.models)) or "none"
            raise ValueError(f"No whisper model {name!r} here (have: {have}).")
        return path

    @property
    def installed(self) -> bool:
        """whisper-cli is there and so is at least one model file."""
        return bool(self.binary_path()) and any(Path(p).is_file() for p in self.models.values())

    @property
    def available(self) -> bool:
        return self.enabled and self.installed

    def describe(self) -> dict:
        """For /api/health and /api/config: what's installed, never secrets."""
        models = []
        for name, path in sorted(self.models.items()):
            try:
                size = Path(path).stat().st_size
            except OSError:
                size = None
            models.append({"name": name, "size": size, "present": size is not None})
        return {
            "enabled": self.enabled,
            "available": self.available,
            "engine": ENGINE,
            "binary": bool(self.binary_path()),
            "models": models,
            "default_model": self.default_model,
            "threads": self.threads,
            "max_threads": MAX_THREADS,
            "vad": bool(self.vad_model and Path(self.vad_model).is_file()),
            "language": self.language,
        }


# --- ranges ---------------------------------------------------------------------------

Range = tuple[float, float]


def union(ranges: Iterable[Range], join: float = 0.0) -> list[Range]:
    """Merge overlapping (or within ``join`` seconds) ranges; sorted, empty ones dropped."""
    out: list[list[float]] = []
    for s, e in sorted((float(s), float(e)) for s, e in ranges if e > s):
        if out and s <= out[-1][1] + join:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(round(s, 3), round(e, 3)) for s, e in out]


def subtract(want: Iterable[Range], done: Iterable[Range], min_len: float = 0.5) -> list[Range]:
    """The parts of ``want`` not covered by ``done`` (pieces shorter than ``min_len`` go)."""
    done = union(done)
    out: list[Range] = []
    for s, e in union(want):
        cur = s
        for ds, de in done:
            if de <= cur or ds >= e:
                continue
            if ds > cur:
                out.append((cur, ds))
            cur = max(cur, de)
            if cur >= e:
                break
        if cur < e:
            out.append((cur, e))
    return [(round(s, 3), round(e, 3)) for s, e in out if e - s >= min_len]


def covered(ranges: Iterable[Range]) -> float:
    return sum(e - s for s, e in union(ranges))


def find_gaps(cues: list[Cue], duration: float | None, min_gap: float = MIN_GAP) -> list[Range]:
    """Every stretch between subtitle lines (and before the first and after the last)
    at least ``min_gap`` seconds long. Machine cues don't count as subtitles."""
    real = union((c.start, c.end) for c in cues if not c.machine)
    end = duration if duration and duration > 0 else (real[-1][1] if real else 0.0)
    gaps: list[Range] = []
    cur = 0.0
    for s, e in real:
        if s - cur >= min_gap:
            gaps.append((cur, s))
        cur = max(cur, e)
    if end - cur >= min_gap:
        gaps.append((cur, end))
    return [(round(s, 3), round(e, 3)) for s, e in gaps]


def chunks(start: float, end: float, size: float | None = None) -> list[Range]:
    """Split a range into pieces of at most ``size`` seconds (the last may be shorter;
    a short tail is folded into the piece before it)."""
    size = size or CHUNK
    out: list[Range] = []
    s = start
    while end - s > size * 1.25:
        out.append((s, s + size))
        s += size
    out.append((s, end))
    return out


# --- whisper output ------------------------------------------------------------------

# Markup whisper copies from the subtitles it learnt from: <i>…</i>, {\an8}.
_TAG_RE = re.compile(r"<[^>]+>|\{[^}]*\}")
# Parenthesised or bracketed sound descriptions: "(dramatic music)", "[Music]", "[BLANK_AUDIO]".
_SOUND_RE = re.compile(r"[\[(][^\])]{0,60}[\])]")
# A segment with nothing but music notes, punctuation and space left.
_NO_WORDS_RE = re.compile(r"^[\W_♪♫]*$")
# Lines whisper is known to invent over silence and credits.
_HALLUCINATIONS = (
    "thanks for watching", "thank you for watching", "thank you so much for watching",
    "please subscribe", "like and subscribe", "subtitles by", "subtitled by",
    "transcribed by", "captions by", "amara.org", "see you in the next video",
    "translated by",
)


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s']", " ", text.lower()).split())


def clean_text(text: str) -> str:
    """Whisper text as a line: sound descriptions dropped, markup and space collapsed."""
    text = _SOUND_RE.sub(" ", _TAG_RE.sub("", text))
    text = " ".join(text.split())
    if text.startswith("- ") and " - " not in text:  # a lone dialogue dash
        text = text[2:]
    return text


# Sounds, not words: a line of nothing else ("♪ Mmm ♪", "Oh, oh") is no use to a search.
_FILLERS = frozenset({"mm", "mmm", "mmmm", "hmm", "hm", "uh", "um", "uhm", "oh", "ah", "ooh",
                      "aah", "huh", "la", "na", "da", "doo", "ba", "whoa", "yeah"})


# The same lines as :func:`_norm` writes them ("amara.org" -> "amara org").
_HALLUCINATION_WORDS = tuple(_norm(h) for h in _HALLUCINATIONS)


def is_hallucination(text: str) -> bool:
    n = _norm(text)
    if not n:
        return True
    if all(w in _FILLERS for w in n.split()):
        return True
    # Only a line that is one, or opens or closes with one: "Thanks for watching!",
    # "Subtitles by the Amara.org community". "It was translated by my mother" is dialogue.
    padded = f" {n} "
    return len(n.split()) <= 12 and any(
        padded.startswith(f" {h} ") or padded.endswith(f" {h} ")
        or (h == "amara org" and f" {h} " in padded)  # a credit wherever it sits
        for h in _HALLUCINATION_WORDS)


def _segments(data: dict, *, offset: float = 0.0,
              keep: Range | None = None) -> Iterator[tuple[dict, float, float, str]]:
    """The segments of whisper.cpp's JSON worth keeping, as ``(segment, start, end,
    text)``: what :func:`parse_whisper_json` and :func:`parse_whisper_words` both read."""
    segs = data.get("transcription") if isinstance(data, dict) else None
    prev = ""
    for seg in segs or []:
        if not isinstance(seg, dict):
            continue
        off = seg.get("offsets") or {}
        try:
            s = float(off.get("from")) / 1000.0 + offset
            e = float(off.get("to")) / 1000.0 + offset
        except (TypeError, ValueError):
            continue
        if e < s:
            e = s
        text = clean_text(str(seg.get("text") or ""))
        if not text or _NO_WORDS_RE.match(text) or is_hallucination(text):
            continue
        n = _norm(text)
        if n == prev:
            continue
        prev = n
        mid = (s + e) / 2
        if keep is not None and not keep[0] <= mid < keep[1]:
            continue
        yield seg, s, e, text


def parse_whisper_json(data: dict, *, offset: float = 0.0,
                       keep: Range | None = None, model: str | None = None) -> list[Cue]:
    """Cues from whisper.cpp's ``-oj``/``-ojf`` JSON (``transcription[].offsets`` in ms).

    ``offset`` is added to every time (the decode started there). With ``keep``, only
    segments whose midpoint falls inside it stay: the context decoded around a chunk
    belongs to its neighbour. Sound descriptions, empty and music-only lines, repeats
    of the line before and whisper's stock outro lines are dropped."""
    out: list[Cue] = []
    for _seg, s, e, text in _segments(data, offset=offset, keep=keep):
        out.append(Cue(index=len(out), start=round(s, 3), end=round(e, 3), text=text,
                       source=MACHINE))
    return out


# --- word timings (POST /api/transcribe) ------------------------------------------------
# whisper.cpp's -ojf JSON lists each segment's tokens with their times. A token is a piece
# of a word (" Hail", "ing"); one that starts with a space starts a new word, and one with
# no letter or digit in it (",", "?") belongs to the word before. Its special tokens
# ([_BEG_], [_TT_42], <|endoftext|>) aren't text.
#
# These token times are the word timings, not -dtw's. Measured on whisper.cpp 1.9.5 with
# small.en (20 words with known boundaries, and real dialogue): a word's end is within about
# 0.13 s, and its start is right except after a pause, where it is the end of the word
# before. -dtw is ignored while flash attention is on (the default); with -nfa its t_dtw
# lands about 0.1 s before each word's end (0.09 s off on average against the tokens'
# 0.13 s), gives no start at all, collapses to one time over music, and the decode without
# flash attention moved later words' token times by up to a second. An uploaded file's
# word times are then moved onto the pauses in its audio (refine_words).

_SPECIAL_TOKEN_RE = re.compile(r"^\s*(\[_[^\]]*\]|<\|[^|]*\|>)\s*$")
_WORDISH_RE = re.compile(r"\w")


def _token_time(tok: dict, key: str) -> float | None:
    try:
        return float((tok.get("offsets") or {})[key]) / 1000.0
    except (KeyError, TypeError, ValueError):
        return None


def _has_word(group: list[dict]) -> bool:
    return any(_WORDISH_RE.search(str(t.get("text") or "")) for t in group)


def words_from_tokens(tokens: list, *, offset: float = 0.0) -> list[dict]:
    """A segment's tokens merged into words: ``[{start, end, text}]`` in file time
    (``offset`` added), each from its first token's start to its last token's end.
    Times never run backwards."""
    groups: list[list[dict]] = []
    for tok in tokens or []:
        if not isinstance(tok, dict):
            continue
        text = str(tok.get("text") or "")
        if not text.strip() or _SPECIAL_TOKEN_RE.match(text):
            continue
        starts_word = text.startswith(" ") and _WORDISH_RE.search(text)
        # A group of punctuation only (a leading quote) takes the next token too.
        if groups and (not starts_word or not _has_word(groups[-1])):
            groups[-1].append(tok)
        else:
            groups.append([tok])
    out: list[dict] = []
    for g in groups:
        text = "".join(str(t.get("text") or "") for t in g).strip()
        text = clean_text(text)
        if not text:
            continue
        s, e = _token_time(g[0], "from"), _token_time(g[-1], "to")
        if s is None or e is None:
            continue
        out.append({"start": s + offset, "end": max(e, s) + offset, "text": text})
    for a, b in zip(out, out[1:]):  # never backwards
        if b["start"] < a["start"]:
            b["start"] = a["start"]
        if b["end"] < b["start"]:
            b["end"] = b["start"]
    return out


def parse_whisper_words(data: dict, *, offset: float = 0.0,
                        keep: Range | None = None) -> list[dict]:
    """Cues with word timings from whisper.cpp's ``-ojf`` JSON: the segments
    :func:`parse_whisper_json` keeps, as ``{start, end, text, machine: true, words}``
    (:func:`words_from_tokens`). A cue reaches out to cover its words; times are
    rounded to the millisecond."""
    out: list[dict] = []
    for seg, s, e, text in _segments(data, offset=offset, keep=keep):
        words = words_from_tokens(seg.get("tokens") or [], offset=offset)
        if words:
            s = min(s, words[0]["start"])
            e = max(e, words[-1]["end"])
        out.append({"start": round(s, 3), "end": round(e, 3), "text": text, "machine": True,
                    "words": [{"start": round(w["start"], 3), "end": round(w["end"], 3),
                               "text": w["text"]} for w in words]})
    return out


def merge_cues(real: list[Cue], machine: list[Cue], *, overlap: float = 0.5,
               dup_ratio: float = 85.0) -> list[Cue]:
    """Subtitle cues with the machine lines that add something, sorted and renumbered.

    A machine line stays only where no subtitle line covers it: less than ``overlap``
    of its length is under subtitle cues, and it isn't a fuzzy duplicate
    (``ratio >= dup_ratio``) of a subtitle line it touches. Subtitle lines always
    win. Nothing stores cue indexes (bookmarks keep times; a search ``index`` is a
    rank), so renumbering is safe."""
    real = [c for c in real if not c.machine]
    spans = union((c.start, c.end) for c in real)
    kept: list[Cue] = []
    for m in machine:
        length = max(m.end - m.start, 0.001)
        under = sum(max(0.0, min(e, m.end) - max(s, m.start)) for s, e in spans)
        if under / length >= overlap:
            continue
        near = [c for c in real if c.start <= m.end + 1.0 and c.end >= m.start - 1.0]
        mn = _norm(m.text)
        if any(fuzz.ratio(mn, _norm(c.text)) >= dup_ratio
               or (len(mn) > 12 and fuzz.partial_ratio(mn, _norm(c.text)) >= 95)
               for c in near):
            continue
        kept.append(m)
    both = sorted([*real, *kept], key=lambda c: (c.start, c.end))
    return [Cue(i, c.start, c.end, c.text, c.speaker, c.source) for i, c in enumerate(both)]


def dedupe_machine(*groups: list[Cue]) -> list[Cue]:
    """Machine cues from several places (the store and a library sidecar copy of it),
    with a line that appears in two kept once."""
    out: list[Cue] = []
    for c in sorted((c for g in groups for c in g), key=lambda c: (c.start, c.end)):
        if out and abs(out[-1].start - c.start) < 1.0 and _norm(out[-1].text) == _norm(c.text):
            continue
        out.append(c)
    return [Cue(i, c.start, c.end, c.text, c.speaker, MACHINE) for i, c in enumerate(out)]


def filter_machine(cues: list[Cue], mode: str) -> list[Cue]:
    """``include`` (all), ``exclude`` (subtitle lines only) or ``only`` (machine only)."""
    if mode == "exclude":
        return [c for c in cues if not c.machine]
    if mode == "only":
        return [c for c in cues if c.machine]
    return cues


# --- running whisper.cpp ---------------------------------------------------------------


# Kept under these names for the transcription code and its tests.
idle_argv = idle.wrap
idle_env = idle.child_env
Terminated = idle.Terminated  # whisper or ffmpeg was told to stop: the server is stopping


def extract_argv(source: str | Path, out_wav: str | Path, *, start: float, duration: float,
                 audio: int = 0, src_rate: int | None = None,
                 input_flags: tuple[str, ...] = ()) -> list[str]:
    """ffmpeg arguments that write ``start..start+duration`` of audio stream ``a:audio``
    as a 16 kHz mono WAV, decoded the way the waveform decodes (anchored seek, so the
    first sample is at ``start`` exactly)."""
    # Decode at the stream's own rate and resample to 16 kHz inside the filter chain. An
    # output -ar after the chain's aresample=first_pts=0 starts the audio seconds late
    # (4 s on Darkplace S01E06's AC3, after an anchored -ss): every line came out early.
    cmd = waveform.decode_args(source, audio=audio, rate=None, start=start,
                               duration=duration, input_flags=input_flags, src_rate=src_rate)
    assert cmd[-5:] == ["-f", "s16le", "-acodec", "pcm_s16le", "-"], cmd[-5:]
    af = cmd.index("-af") + 1
    cmd[af] += f",aresample={SAMPLE_RATE}"
    return cmd[:-5] + ["-f", "wav", "-acodec", "pcm_s16le", "-y", str(out_wav)]


def whisper_argv(cfg: WhisperConfig, model_path: str, wav: str | Path, out_base: str | Path,
                 *, prompt: str | None = None, vad: bool = False,
                 full: bool = False) -> list[str]:
    """``whisper-cli`` arguments: JSON out, English, capped threads, no console text.

    ``vad`` (Silero, when a VAD model is configured) skips what it hears as non-speech.
    Only whole-file runs use it (:func:`use_vad`): on a home library it dropped every sung line
    of the Darkplace song, the very lines a range or a gap is transcribed for. A seed
    ``prompt`` of the file's names made small.en write a single "." there, so runs
    don't use one (M21 phase 0).

    ``full`` writes ``-ojf`` JSON: each segment's tokens and their times, the word
    timings (:func:`words_from_tokens`)."""
    binary = cfg.binary_path() or cfg.binary
    if os.sep in binary:
        binary = os.path.abspath(binary)
    cmd = [binary, "-m", os.path.abspath(model_path), "-f", os.path.abspath(wav),
           "-t", str(_clamp_threads(cfg.threads)), "-l", cfg.language,
           "-ojf" if full else "-oj", "-of", os.path.abspath(out_base), "-np"]
    if vad and cfg.vad_model:
        cmd += ["--vad", "-vm", os.path.abspath(cfg.vad_model)]
    if prompt:
        cmd += ["--prompt", prompt[:600]]
    return cmd


def use_vad(mode: str) -> bool:
    """Whether a run of ``mode`` uses voice activity detection: a whole file (a podcast's
    silences) yes; a range or the gaps, which are mostly songs and music, no."""
    return mode == "file"


class Cancelled(Exception):
    """The run was cancelled; the chunks finished before that are kept."""


def _run(argv: list[str], *, cancelled: Callable[[], bool] | None, timeout: float,
         cwd: str | Path | None = None) -> str:
    """Run one idle-priority subprocess; kill it if ``cancelled()`` turns true, or if this
    process stops waiting for any other reason (Ctrl-C: the child is in its own session,
    so the terminal's SIGINT never reaches it). ``cwd`` should be a directory of ours:
    ``python -m`` puts the working directory first on the import path."""
    proc = subprocess.Popen(idle_argv(argv), stdout=subprocess.DEVNULL, env=idle_env(),
                            stderr=subprocess.PIPE, start_new_session=True,
                            cwd=cwd or tempfile.gettempdir())
    err: list[bytes] = []
    reader = threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                if cancelled is not None and cancelled():
                    proc.kill()
                    proc.wait()
                    raise Cancelled()
                if time.monotonic() > deadline:
                    proc.kill()
                    proc.wait()
                    raise RuntimeError(f"{Path(argv[0]).name} took over {timeout:.0f} s")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        reader.join(timeout=5)
    stderr = b"".join(err).decode(errors="replace")
    if idle.terminated(argv[0], proc.returncode):
        raise Terminated(Path(argv[0]).name)
    if proc.returncode != 0:
        tail = [ln for ln in stderr.strip().splitlines() if ln.strip()][-1:] or ["no output"]
        raise RuntimeError(f"{Path(argv[0]).name} failed ({proc.returncode}): {tail[0]}")
    return stderr


def transcribe_range(source: str | Path, start: float, end: float, *, cfg: WhisperConfig,
                     model: str | None = None, audio: int = 0, src_rate: int | None = None,
                     prompt: str | None = None, vad: bool = False,
                     cancelled: Callable[[], bool] | None = None,
                     media_duration: float | None = None, workdir: str | Path | None = None,
                     second_look: bool = False, skip: Iterable[Range] = (),
                     look_budget: LookBudget | None = None) -> list[Cue]:
    """Transcribe one stretch (at most a chunk or so) of ``source``'s audio. Returns its
    machine cues in file time. Decodes ``CONTEXT`` seconds either side and keeps only
    the lines that belong inside ``start..end``.

    With ``second_look`` (range and gaps runs, :func:`use_second_look`), every stretch
    of ``HOLE`` seconds or more where whisper heard nothing, outside ``skip`` (the
    subtitle lines) and not quiet, is heard again on its own (:func:`_second_look`), out
    of ``look_budget`` (the run's, so a gaps run of many short gaps hears at most about
    half of it again). A second look that fails keeps the first pass's lines."""
    import wave

    model_path = cfg.model_path(model)
    source = os.path.abspath(source)
    lo = max(0.0, start - CONTEXT)
    hi = end + CONTEXT
    if media_duration:
        hi = min(hi, media_duration)
    model = model or cfg.default_model
    with tempfile.TemporaryDirectory(prefix="qc-stt-", dir=workdir) as tmp:
        tmp = os.path.abspath(tmp)
        wav = Path(tmp) / "a.wav"
        # The decode's first sample is at the anchored start, which can differ from lo
        # by under a sample: count from where it really starts.
        t0 = waveform.anchored_start(lo, src_rate) if (lo and src_rate) else lo
        _run(extract_argv(source, wav, start=lo, duration=hi - lo, audio=audio,
                          src_rate=src_rate), cancelled=cancelled, timeout=600, cwd=tmp)
        if not wav.exists() or wav.stat().st_size <= 44:
            return []
        data = _whisper(cfg, model_path, wav, Path(tmp) / "out", prompt=prompt, vad=vad,
                        cancelled=cancelled, seconds=hi - lo, cwd=tmp)
        cues = parse_whisper_json(data, offset=t0, keep=(start, end), model=model)
        if second_look and not vad:
            try:
                cues = _second_look(cfg, model_path, wav, t0, (start, end), cues, skip=skip,
                                    model=model, cancelled=cancelled, cwd=tmp,
                                    budget=look_budget)
            except Terminated:
                raise  # the server is stopping: this chunk is heard again, whole
            except (RuntimeError, OSError, EOFError, wave.Error):
                pass  # a look whisper couldn't finish: the first pass still stands
    return cues


def _whisper(cfg: WhisperConfig, model_path: str, wav: Path, out: Path, *, seconds: float,
             cwd: str, prompt: str | None = None, vad: bool = False,
             cancelled: Callable[[], bool] | None = None) -> dict:
    """One whisper-cli run over ``wav``; its JSON."""
    _run(whisper_argv(cfg, model_path, wav, out, prompt=prompt, vad=vad),
         cancelled=cancelled, timeout=max(600.0, seconds * 20), cwd=cwd)
    try:
        return json.loads(out.with_suffix(".json").read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"whisper-cli wrote no readable transcript: {exc}") from exc


# --- the second look (D-047) ----------------------------------------------------------
# whisper hears audio 30 s at a time and moves on from the last timestamp it wrote. A sung
# line near the end of one of those windows is sometimes dropped, and which lines that hits
# depends only on where the decode starts: measured on a home server, small.en missed two of
# Darkplace S01E06's sung lines from one start and none 4 s later; medium.en missed none,
# then three, and heard nothing of a Glee song from one start. No decoding option (-nfa,
# -mc 0, -dtw) helped. So a stretch of a range or a gap where whisper heard
# nothing, and that isn't quiet, is heard again on its own, starting at a breath just
# before it: only the holes (an extra whisper window or two a minute of music, none in
# dialogue), and it finds lines the first pass dropped without trusting either pass alone.

# A stretch this long with no line in it (nor a subtitle line) gets a second look.
HOLE = 4.0
# Audio heard before and after a hole on its second look. Little before: a look that starts
# inside the line before the hole (1 s or more back, on Darkplace S01E06) hears only that
# line, stretched over the whole window. Where the first pass says a line ends is only
# roughly where the singing stops, so a look starts at the quietest moment (a breath) from
# LOOK_BEFORE before the hole to QUIET_SEEK into it.
LOOK_BEFORE = 0.5
QUIET_SEEK = 2.0
LOOK_AFTER = 3.0
# Holes this close together share one second look (whisper hears 30 s at a time).
LOOK_SPAN = 28.0
# A hole with less than MIN_LOUD seconds louder than QUIET_DB (RMS, dBFS) has nothing to hear.
QUIET_DB = -45.0
MIN_LOUD = 1.0
# At most this much audio is heard a second time, as a share of the range.
LOOK_SHARE = 0.5


def holes(cues: list[Cue], span: Range, skip: Iterable[Range] = (),
          min_len: float = HOLE) -> list[Range]:
    """The stretches of ``span``, at least ``min_len`` long, with no cue and no ``skip``
    range in them."""
    return subtract([span], [*((c.start, c.end) for c in cues), *skip], min_len=min_len)


def look_windows(found: list[Range], span: Range, budget: float) -> list[tuple[Range, list[Range]]]:
    """Group holes into second-look windows: ``(window, its holes)``, each window the holes
    from ``LOOK_BEFORE`` before to ``LOOK_AFTER`` after, at most ``LOOK_SPAN`` long, inside
    ``span``. Windows stop once they'd take more than ``budget`` seconds of audio."""
    out: list[tuple[Range, list[Range]]] = []
    longest = LOOK_SPAN - LOOK_BEFORE - LOOK_AFTER
    for s, e in found:
        # A hole longer than a window is looked at from its start, a window at a time.
        while e - s > 0:
            piece = (s, min(e, s + longest))
            if out and piece[1] + LOOK_AFTER - out[-1][0][0] <= LOOK_SPAN:
                (ws, _), hs = out[-1]
                out[-1] = ((ws, min(span[1], piece[1] + LOOK_AFTER)), [*hs, piece])
            else:
                out.append(((max(span[0], piece[0] - LOOK_BEFORE),
                             min(span[1], piece[1] + LOOK_AFTER)), [piece]))
            s = piece[1]
    kept, used = [], 0.0
    for w, hs in out:
        used += w[1] - w[0]
        if used > budget:
            break
        kept.append((w, hs))
    return kept


def _wav_slice(wav: Path, a: float, b: float, out: Path) -> float:
    """Write seconds ``a..b`` of a 16 kHz mono WAV to ``out``; returns the slice's start
    (on the sample grid)."""
    import wave

    with wave.open(str(wav), "rb") as r:
        rate = r.getframerate()
        i = max(0, int(round(a * rate)))
        n = max(0, min(r.getnframes(), int(round(b * rate))) - i)
        r.setpos(min(i, r.getnframes()))
        frames = r.readframes(n)
        params = r.getparams()
    with wave.open(str(out), "wb") as w:
        w.setparams(params)
        w.writeframes(frames)
    return i / rate


def _wav_frames(wav: Path, a: float, b: float, frame: float = 0.1) -> tuple[list[float], float]:
    """Mean square of each ``frame``-second frame of seconds ``a..b`` of a 16-bit WAV, and
    the time (from the WAV's start) of the first frame."""
    import array
    import wave

    with wave.open(str(wav), "rb") as r:
        rate = r.getframerate()
        i = min(max(0, int(a * rate)), r.getnframes())
        r.setpos(i)
        raw = r.readframes(max(0, int((b - a) * rate)))
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    n = max(1, int(frame * rate))
    return [sum(x * x for x in samples[j:j + n]) / n
            for j in range(0, len(samples) - n + 1, n)], i / rate


def quiet_start(wav: Path, a: float, b: float, frame: float = 0.1) -> float:
    """The start of the quietest ``frame`` in seconds ``a..b`` of a WAV (the earliest on a
    tie), or ``a`` when there's nothing to measure."""
    frames, t0 = _wav_frames(wav, a, b, frame)
    if not frames:
        return a
    k = min(range(len(frames)), key=lambda j: frames[j])
    return t0 + k * frame


def _loud_seconds(wav: Path, a: float, b: float, frame: float = 0.1) -> float:
    """How much of seconds ``a..b`` of a 16-bit WAV is louder than ``QUIET_DB`` (RMS over
    ``frame``-second frames)."""
    frames, _ = _wav_frames(wav, a, b, frame)
    floor = (32768 * 10 ** (QUIET_DB / 20)) ** 2
    return sum(1 for f in frames if f > floor) * frame


def _is_repeat(c: Cue, cues: list[Cue]) -> bool:
    """``c`` says what a line near it already says: the same line, or a part of it (a
    second look that starts in the line before a hole hears its last word: "Last" after
    "…was too hot to last"). A line that holds a neighbour and more ("I'm a one-track
    lover, down a two-way lane" beside "Two-way lane") is new."""
    n = _norm(c.text)
    for o in cues:
        if o.start > c.end + 2.0 or o.end < c.start - 2.0:
            continue
        on = _norm(o.text)
        if fuzz.ratio(n, on) >= 85:
            return True
        if len(n) <= len(on) and fuzz.partial_ratio(n, on) >= (90 if len(n) > 8 else 100):
            return True
    return False


@dataclass
class LookBudget:
    """Seconds of audio a run's second looks may still hear (D-047: about half of what it
    transcribes, at least one window), shared by its chunks."""

    left: float

    @classmethod
    def of(cls, seconds: float) -> LookBudget:
        return cls(max(LOOK_SPAN, seconds * LOOK_SHARE))


def _second_look(cfg: WhisperConfig, model_path: str, wav: Path, t0: float, span: Range,
                 cues: list[Cue], *, skip: Iterable[Range], model: str,
                 cancelled: Callable[[], bool] | None, cwd: str,
                 budget: LookBudget | None = None) -> list[Cue]:
    """``cues`` plus what whisper hears in each of its holes when it hears them on their
    own (see the comment above :data:`HOLE`), within ``budget`` (this span's own share
    when there is none)."""
    found = [h for h in holes(cues, span, skip)
             if _loud_seconds(wav, h[0] - t0, h[1] - t0) >= MIN_LOUD]
    if not found:
        return cues
    added: list[Cue] = []
    if budget is None:
        budget = LookBudget.of(span[1] - span[0])
    # A window may reach into the context decoded around the range (a hole at its edge).
    around = (max(t0, span[0] - CONTEXT), span[1] + CONTEXT)
    windows = look_windows(found, around, budget.left)
    budget.left -= sum(we - ws for (ws, we), _ in windows)
    for n, ((ws, we), hs) in enumerate(windows):
        first = hs[0]
        seek_end = min(first[1], first[0] + QUIET_SEEK)
        ws = max(around[0], t0 + quiet_start(wav, ws - t0, seek_end - t0))
        piece = Path(cwd) / f"look{n}.wav"
        off = t0 + _wav_slice(wav, ws - t0, we - t0, piece)
        data = _whisper(cfg, model_path, piece, Path(cwd) / f"look{n}", seconds=we - ws,
                        cwd=cwd, cancelled=cancelled)
        for c in parse_whisper_json(data, offset=off, model=model):
            mid = (c.start + c.end) / 2
            if any(a <= mid < b for a, b in hs) and not _is_repeat(c, [*cues, *added]):
                added.append(c)
    both = sorted([*cues, *added], key=lambda c: (c.start, c.end))
    return [Cue(i, c.start, c.end, c.text, source=MACHINE) for i, c in enumerate(both)]


def use_second_look(mode: str) -> bool:
    """Whether a run of ``mode`` takes a second look at its holes: a range or the gaps
    (songs and lines over music, where whisper drops the most) yes; a whole file, whose
    VAD already skips what isn't speech, no."""
    return mode != "file"


# --- the transcript store -------------------------------------------------------------


@dataclass
class Transcript:
    """A file's machine transcript: what was transcribed (``ranges``) and what it said."""

    path: str
    media_mtime: float
    media_size: int
    language: str = "en"
    ranges: list[Range] = field(default_factory=list)
    cues: list[Cue] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    updated: float = 0.0

    def to_json(self) -> dict:
        return {
            "version": STORE_VERSION, "engine": ENGINE, "path": self.path,
            "media_mtime": self.media_mtime, "media_size": self.media_size,
            "language": self.language, "models": self.models, "updated": self.updated,
            "ranges": [list(r) for r in self.ranges],
            "cues": [{"start": c.start, "end": c.end, "text": c.text} for c in self.cues],
        }

    @classmethod
    def from_json(cls, d: dict) -> "Transcript":
        cues = [Cue(i, float(c["start"]), float(c["end"]), str(c["text"]), source=MACHINE)
                for i, c in enumerate(d.get("cues") or [])]
        return cls(path=d["path"], media_mtime=float(d["media_mtime"]),
                   media_size=int(d.get("media_size") or 0),
                   language=d.get("language") or "en",
                   ranges=[(float(s), float(e)) for s, e in d.get("ranges") or []],
                   cues=cues, models=list(d.get("models") or []),
                   updated=float(d.get("updated") or 0))

    def summary(self) -> dict:
        return {"ranges": [list(r) for r in self.ranges], "covered": round(covered(self.ranges), 1),
                "lines": len(self.cues), "models": self.models, "language": self.language,
                "updated": self.updated, "engine": ENGINE}


# EN-7, measured on a home server at 8 chunk edges of a podcast (VAD) and a Darkplace episode: a
# line that runs across a chunk's edge is heard by both chunks, each with the CONTEXT
# decoded past the edge, and each can place its midpoint on its own side, so 3 lines were
# kept twice ("So those of you that aren't aware…" at 178-182 s from both chunks). None of
# the 42 lines near an edge was lost. A line of one chunk that overlaps a line of the other
# at their shared edge and says the same words is a repeat: the longer of the two stays.
SEAM_OVERLAP = 0.4  # of the shorter line's length
SEAM_SAME = 70.0  # partial_ratio of the two lines' words


def seam_repeats(old: list[Cue], new: list[Cue], span: Range) -> tuple[list[Cue], list[Cue]]:
    """``old`` (the lines kept around ``span``) and ``new`` (the lines heard in it) with a
    line heard on both sides of one of ``span``'s edges kept once, the longer version.
    Only lines within ``CONTEXT`` of an edge are compared."""
    s, e = span
    near = lambda c, x: c.start < x + CONTEXT and c.end > x - CONTEXT  # noqa: E731
    dropped_old: set[int] = set()
    kept_new: list[Cue] = []
    for n in new:
        twin = None
        # A range shorter than 2 x CONTEXT has a line near both edges: try each.
        for edge in (x for x in (s, e) if near(n, x)):
            if twin is not None:
                break
            for i, o in enumerate(old):
                if i in dropped_old or not near(o, edge):
                    continue
                shorter = max(min(o.end - o.start, n.end - n.start), 0.001)
                overlap = min(o.end, n.end) - max(o.start, n.start)
                if overlap >= SEAM_OVERLAP * shorter and \
                        fuzz.partial_ratio(_norm(o.text), _norm(n.text)) >= SEAM_SAME:
                    twin = i
                    break
        if twin is None:
            kept_new.append(n)
        elif len(_norm(n.text)) > len(_norm(old[twin].text)):
            dropped_old.add(twin)
            kept_new.append(n)
    return [o for i, o in enumerate(old) if i not in dropped_old], kept_new


def _stat(path: Path) -> tuple[float, int]:
    st = path.stat()
    return st.st_mtime, st.st_size


def _current(media: str | Path, mtime: float, size: int) -> bool:
    """Whether ``media`` is still the file a transcript of ``(mtime, size)`` was made of.
    A file that's gone or unreadable counts as current: still show what we have."""
    try:
        now_mtime, now_size = _stat(Path(media))
    except OSError:
        return True
    return abs(now_mtime - mtime) <= 1e-3 and not (size and now_size != size)


# A store file's media stamp: the (mtime, size) of the file it transcribes, or None when it
# isn't a transcript this version reads.
Stamp = tuple[float, int] | None
# Why :meth:`TranscriptStore.orphans` lists a store file.
GONE, STALE, UNREADABLE, PARTIAL = "gone", "stale", "unreadable", "partial"
# A temp file a save left behind is a leftover only once it's this old (seconds).
PARTIAL_AGE = 3600.0


@dataclass(frozen=True)
class Orphan:
    """A store file no current transcript needs (:meth:`TranscriptStore.orphans`)."""

    file: Path
    path: str | None  # the media file it transcribed, when it can be read
    reason: str  # GONE, STALE (the media changed since), UNREADABLE or PARTIAL

    def to_json(self) -> dict:
        return {"file": self.file.name, "path": self.path, "reason": self.reason}


def _read_header(f: Path) -> dict | None:
    """A store file's JSON when it is a transcript this version reads (its name is its
    path's hash), else None."""
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(d, dict) or d.get("version") != STORE_VERSION:
        return None
    path = d.get("path")
    if not isinstance(path, str) or hashlib.sha256(path.encode()).hexdigest() + ".json" != f.name:
        return None
    return d


@dataclass(frozen=True)
class _Head:
    """What a store file says about itself, without its lines: ``kind`` is ``ok`` (a
    transcript this version reads), ``newer`` (a later quipclipper's), ``unreadable`` or
    ``missing``; ``path`` the media file it names; ``stamp`` the media stamp it was made of."""

    kind: str
    path: str | None = None
    stamp: Stamp = None


def _read_head(f: Path) -> _Head:
    d = _read_header(f)
    if d is not None:
        try:
            stamp = (float(d["media_mtime"]), int(d.get("media_size") or 0))
        except (KeyError, TypeError, ValueError):
            stamp = None
        return _Head("ok", d["path"], stamp)
    try:
        raw = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _Head("missing")
    except (OSError, json.JSONDecodeError):
        return _Head("unreadable")
    path = raw.get("path") if isinstance(raw, dict) else None
    path = path if isinstance(path, str) else None
    if isinstance(raw, dict) and isinstance(raw.get("version"), int) \
            and raw["version"] > STORE_VERSION:
        return _Head("newer", path)
    return _Head("unreadable", path)


def _root_present(root: Path, mounted: dict[Path, bool]) -> bool:
    """``root`` is there and has something in it (an unmounted disk's mount point is an
    empty folder)."""
    if root not in mounted:
        try:
            with os.scandir(root) as it:
                mounted[root] = next(it, None) is not None
        except OSError:
            mounted[root] = False
    return mounted[root]


def _exists(p: Path) -> bool | None:
    """Whether ``p`` is there; None when that can't be told (no permission to look)."""
    try:
        p.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    return True


def _folder_present(media: Path, roots: list[Path] | None, mounted: dict[Path, bool]) -> bool:
    """Whether ``media``'s absence can be trusted: under a library root that is there and
    not empty, the nearest folder of its path that still exists has something in it (an
    unmounted disk mounted inside a root, or on its own, leaves an empty folder). Without
    roots, the file's own folder must be there and not empty."""
    if roots is None:
        return _root_present(media.parent, mounted)
    root = next((r for r in roots if media.is_relative_to(r)), None)
    if root is None or not _root_present(root, mounted):
        return False
    d = media.parent
    while d != root and d.is_relative_to(root):
        there = _exists(d)
        if there is None:
            return False
        if there:
            break
        d = d.parent
    return _root_present(d, mounted)


def _orphan_reason(head: _Head, roots: list[Path] | None, mounted: dict[Path, bool],
                   stale: bool) -> tuple[str | None, str | None]:
    """Why the store file ``head`` describes is an orphan (GONE, STALE, UNREADABLE), or
    None; and the media path it names."""
    if head.kind == "missing":
        return None, None
    if head.kind == "newer":
        return None, head.path  # a newer quipclipper's: not ours to judge
    if head.kind != "ok":
        return UNREADABLE, head.path
    media = Path(head.path)
    there = _exists(media)
    if there is None:
        return None, str(media)
    if there:
        if stale and (head.stamp is None or not _current(media, *head.stamp)):
            return STALE, str(media)
        return None, str(media)
    return (GONE if _folder_present(media, roots, mounted) else None), str(media)


class TranscriptStore:
    """Machine transcripts in ``<dir>/<sha256(path)>.json``, one per media file.

    Keyed on the media file and checked against its mtime and size, not the subtitle
    source's, so changing a file's subtitles keeps its transcript; replacing the media
    retires it (nothing reads it any more, and :meth:`clean` can delete it on request).
    Writes are atomic (temp file + rename)."""

    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self._lock = threading.Lock()
        # file name -> ((its mtime_ns, size), its media stamp): each store file is read
        # once per change, so a listing can tell a stale transcript without reading it.
        self._stamps: dict[str, tuple[tuple[int, int], _Head]] = {}
        self._stamps_lock = threading.Lock()

    def _file(self, media: str | Path) -> Path:
        return self.dir / (hashlib.sha256(str(media).encode()).hexdigest() + ".json")

    def load(self, media: str | Path) -> Transcript | None:
        """The current transcript of ``media``, or None (none, unreadable, or stale)."""
        f = self._file(media)
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            if d.get("version") != STORE_VERSION or d.get("path") != str(media):
                return None
            t = Transcript.from_json(d)
        except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
            return None
        return t if _current(media, t.media_mtime, t.media_size) else None

    def has(self, media: str | Path) -> bool:
        return self.load(media) is not None

    def exists(self, media: str | Path, names: dict[str, Stamp] | None = None) -> bool:
        """Cheap: ``media`` has a current transcript (one stat of the media, the store
        file read only when it changed). For listings that check many files; ``names``
        (from :meth:`names`) spares a stat of the store file each."""
        # The store name without a Path: this runs once per file of a library search.
        name = hashlib.sha256(str(media).encode()).hexdigest() + ".json"
        if names is None:
            names = self._stamp_of(name)
        if names.get(name) is None:
            return False
        mtime, size = names[name]
        return _current(media, mtime, size)

    def names(self) -> dict[str, Stamp]:
        """The store's transcripts: file name -> the media stamp it was made of, for
        :meth:`exists` over many files."""
        out: dict[str, Stamp] = {}
        try:
            entries = [e for e in os.scandir(self.dir) if e.name.endswith(".json")]
        except OSError:
            return out
        with self._stamps_lock:
            for e in entries:
                with contextlib.suppress(OSError):
                    out[e.name] = self._stamp(Path(e.path), e.stat())
            for gone in set(self._stamps) - set(out):
                del self._stamps[gone]
        return out

    def _stamp_of(self, name: str) -> dict[str, Stamp]:
        f = self.dir / name
        try:
            st = f.stat()
        except OSError:
            return {}
        with self._stamps_lock:
            return {name: self._stamp(f, st)}

    def _stamp(self, f: Path, st: os.stat_result) -> Stamp:
        """``f``'s media stamp, read again only when ``f`` changed. Hold _stamps_lock."""
        key = (st.st_mtime_ns, st.st_size)
        hit = self._stamps.get(f.name)
        if hit is None or hit[0] != key:
            hit = (key, _read_head(f))
            self._stamps[f.name] = hit
        return hit[1].stamp

    def _head(self, f: Path) -> _Head:
        """``f``'s :class:`_Head`, cached like its stamp (read again only when it changed)."""
        try:
            st = f.stat()
        except FileNotFoundError:
            return _Head("missing")
        except OSError:
            return _read_head(f)
        key = (st.st_mtime_ns, st.st_size)
        with self._stamps_lock:
            hit = self._stamps.get(f.name)
            if hit is None or hit[0] != key:
                hit = (key, _read_head(f))
                self._stamps[f.name] = hit
            return hit[1]

    def orphans(self, roots: Iterable[str | Path] | None = None, *,
                stale: bool = False) -> list[Orphan]:
        """Store files no current transcript needs: transcripts of media files that are
        gone, unreadable ones (an older store format, a broken file), a save's leftover
        temp files, and with ``stale`` those of media files replaced since.

        A media file counts as gone only where that can be told: with ``roots`` (the
        library), it is under a root that is there and not empty, the nearest folder of
        its path that is still there isn't empty (a disk that isn't mounted, at the root
        or inside it, doesn't delete its transcripts), and the file isn't; a transcript of
        a file under no root is left alone. Without ``roots``, its own folder is there and
        not empty and the file isn't. Nothing is deleted here (:meth:`clean` does that)."""
        live = None if roots is None else [Path(r) for r in roots]
        mounted: dict[Path, bool] = {}
        out: list[Orphan] = []
        try:
            entries = sorted(os.scandir(self.dir), key=lambda e: e.name)
        except OSError:
            return out
        now = time.time()
        for e in entries:
            f = Path(e.path)
            if e.name.endswith(".tmp"):
                if not e.is_file(follow_symlinks=False):
                    continue
                with contextlib.suppress(OSError):
                    if now - e.stat().st_mtime > PARTIAL_AGE:
                        out.append(Orphan(f, None, PARTIAL))
                continue
            if not e.name.endswith(".json") or not e.is_file(follow_symlinks=False):
                continue
            reason, path = _orphan_reason(self._head(f), live, mounted, stale)
            if reason:
                out.append(Orphan(f, path, reason))
        return out

    def clean(self, roots: Iterable[str | Path] | None = None, *,
              stale: bool = False) -> list[Orphan]:
        """Delete what :meth:`orphans` lists (each checked again just before it goes, so
        a transcript saved meanwhile stays). Returns what was deleted. Only ever on a
        user's request (D-037): nothing calls this on a timer or a scan."""
        roots = None if roots is None else [Path(r) for r in roots]
        removed: list[Orphan] = []
        for o in self.orphans(roots, stale=stale):
            with self._lock:
                if o.reason != PARTIAL:
                    again, _ = _orphan_reason(_read_head(o.file), roots, {}, stale)
                    if again != o.reason:
                        continue
                try:
                    o.file.unlink()
                except OSError:
                    continue  # gone meanwhile, or not ours to delete: the rest still go
            removed.append(o)
        return removed

    def save(self, t: Transcript) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(t.to_json(), ensure_ascii=False)
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self._file(t.path))
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def add(self, media: str | Path, done: Range, cues: list[Cue], *, model: str,
            language: str = "en") -> Transcript:
        """Record that ``done`` was transcribed with ``model``, saying ``cues``. Lines the
        store held inside ``done`` are replaced (a re-run with a better model wins), and a
        line heard on both sides of one of its edges is kept once (:func:`seam_repeats`)."""
        media = Path(media)
        with self._lock:
            t = self.load(media)
            if t is None:
                mtime, size = _stat(media)
                t = Transcript(path=str(media), media_mtime=mtime, media_size=size,
                               language=language)
            s, e = done
            keep = [c for c in t.cues if not (s <= (c.start + c.end) / 2 < e)]
            keep, cues = seam_repeats(keep, cues, done)
            merged = sorted([*keep, *cues], key=lambda c: (c.start, c.end))
            t.cues = [Cue(i, c.start, c.end, c.text, source=MACHINE) for i, c in enumerate(merged)]
            t.ranges = union([*t.ranges, done], join=0.05)
            if model not in t.models:
                t.models.append(model)
            t.updated = time.time()
            self.save(t)
            return t

    def clear(self, media: str | Path) -> bool:
        try:
            self._file(media).unlink()
            return True
        except FileNotFoundError:
            return False

    def all(self) -> Iterator[Transcript]:
        for f in sorted(self.dir.glob("*.json")):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                if d.get("version") == STORE_VERSION:
                    yield Transcript.from_json(d)
            except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue

    @contextlib.contextmanager
    def exclusive(self, cancelled: Callable[[], bool] | None = None) -> Iterator[None]:
        """One transcription at a time per store, across processes (a CLI run and the
        server sharing a state dir wait for each other). Raises :class:`Cancelled` if
        ``cancelled()`` turns true while waiting."""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".lock", "w") as fh:
            try:
                import fcntl
            except ImportError:  # pragma: no cover - Windows: in-process only
                with self._lock:
                    yield
                return
            while True:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if cancelled is not None and cancelled():
                        raise Cancelled() from None
                    time.sleep(0.5)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def default_store_dir() -> Path:
    """Where the CLI keeps transcripts when it runs whisper itself."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "quipclipper" / "transcripts"


# --- running a request ------------------------------------------------------------------


def plan_ranges(mode: str, *, real: list[Cue], duration: float | None, done: list[Range],
                start: float | None = None, end: float | None = None,
                redo: bool = False) -> list[Range]:
    """What a request still has to transcribe.

    ``range``: ``start..end``; ``gaps``: every gap between subtitle lines; ``file``:
    the whole file. Unless ``redo``, parts transcribed before are skipped."""
    if mode == "range":
        if start is None or end is None or end <= start:
            raise ValueError("A range needs a start before its end.")
        if end > MAX_SECONDS:
            raise ValueError("That range ends past any media file's length.")
        hi = min(end, duration) if duration else end
        want = [(max(0.0, start), hi)]
    elif mode == "gaps":
        want = find_gaps(real, duration)
    elif mode == "file":
        if not duration:
            raise ValueError("Can't tell how long this file is.")
        want = [(0.0, duration)]
    else:
        raise ValueError(f"Unknown mode {mode!r}: range, gaps or file.")
    return union(want) if redo else subtract(want, done)


def first_seconds(ranges: Iterable[Range], seconds: float) -> list[Range]:
    """The first ``seconds`` of ``ranges``: what a :func:`run` over them has heard, from
    the ``done`` its ``progress`` reports."""
    out = []
    for a, b in ranges:
        if seconds <= 0:
            break
        out.append((a, min(b, a + seconds)))
        seconds -= b - a
    return out


def run(store: TranscriptStore, media: str | Path, ranges: list[Range], *, cfg: WhisperConfig,
        model: str | None = None, audio: int = 0, real: list[Cue] | None = None,
        duration: float | None = None, vad: bool = False, second_look: bool = False,
        progress: Callable[[float, float], None] | None = None,
        cancelled: Callable[[], bool] | None = None) -> Transcript | None:
    """Transcribe ``ranges`` of ``media`` chunk by chunk, saving each chunk as it finishes.

    ``second_look`` hears each hole whisper left again (:func:`use_second_look`; the
    subtitle lines in ``real`` aren't holes). ``progress(done_seconds, total_seconds)``
    is called after each chunk. Raises :class:`Cancelled` when ``cancelled()`` turns
    true (finished chunks are kept)."""
    model = model or cfg.default_model
    cfg.model_path(model)  # fail before decoding anything
    media = Path(media)
    pieces = [c for s, e in ranges for c in chunks(s, e)]
    total = sum(e - s for s, e in pieces)
    src_rate = waveform.native_rate(media, audio)
    subtitled = [(c.start, c.end) for c in real or [] if not c.machine]
    looks = LookBudget.of(total)
    done = 0.0
    t = None
    if progress:
        progress(0.0, total)
    with store.exclusive(cancelled):
        for s, e in pieces:
            if cancelled is not None and cancelled():
                raise Cancelled()
            cues = transcribe_range(media, s, e, cfg=cfg, model=model, audio=audio,
                                    src_rate=src_rate, vad=vad, cancelled=cancelled,
                                    media_duration=duration, second_look=second_look,
                                    skip=subtitled, look_budget=looks)
            t = store.add(media, (s, e), cues, model=model, language=cfg.language)
            done += e - s
            if progress:
                progress(done, total)
    return t if t is not None else store.load(media)


# --- one audio file sent to be transcribed (POST /api/transcribe, transcribe.file) ------
# An app such as LeadStinger sends a sample's audio and gets its lines back with word
# timings, in seconds inside that file. Nothing is stored: no transcript, no sidecar; the
# caller keeps the result. The file is decoded once to 16 kHz mono (which also proves it
# is audio and measures it), then heard chunk by chunk like any range.

# Defaults of the caps a server puts on one upload (QC_TRANSCRIBE_UPLOAD_MAX_MB and
# QC_TRANSCRIBE_UPLOAD_MAX_SECONDS; 0 turns uploads off): a 5-minute 48 kHz stereo WAV fits.
UPLOAD_MAX_MB = 64
UPLOAD_MAX_SECONDS = 300.0


class UnreadableAudio(ValueError):
    """ffmpeg found no audio it could decode in the file."""


class TooLong(ValueError):
    """The audio runs longer than the duration cap."""

    def __init__(self, seconds: float, limit: float) -> None:
        super().__init__(f"The audio is longer than {limit:g} s, the most this server "
                         "transcribes in one file.")
        self.seconds = seconds
        self.limit = limit


@dataclass(frozen=True)
class UploadLimits:
    """The caps on one uploaded file: bytes and seconds. Either at 0 (or below) turns
    uploads off."""

    max_bytes: int = UPLOAD_MAX_MB * 1024 * 1024
    max_seconds: float = UPLOAD_MAX_SECONDS

    @property
    def enabled(self) -> bool:
        return self.max_bytes > 0 and self.max_seconds > 0

    @classmethod
    def from_env(cls, env=None) -> "UploadLimits":
        e = os.environ if env is None else env

        def num(name: str, default: float) -> float:
            raw = (e.get(name) or "").strip()
            try:
                return float(raw) if raw else default
            except ValueError:
                return default

        mb = num("QC_TRANSCRIBE_UPLOAD_MAX_MB", UPLOAD_MAX_MB)
        return cls(max_bytes=int(mb * 1024 * 1024),
                   max_seconds=num("QC_TRANSCRIBE_UPLOAD_MAX_SECONDS", UPLOAD_MAX_SECONDS))

    def describe(self) -> dict | bool:
        """``{max_bytes, max_seconds}``, or False when uploads are off."""
        if not self.enabled:
            return False
        return {"max_bytes": self.max_bytes, "max_seconds": self.max_seconds}


def convert_argv(source: str | Path, out_wav: str | Path, *, limit: float) -> list[str]:
    """ffmpeg arguments that write the first audio stream of ``source`` as a 16 kHz mono
    WAV, at most ``limit`` seconds of it."""
    return ["ffmpeg", "-nostdin", "-v", "error", "-i", os.path.abspath(source),
            "-map", "0:a:0", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-t", f"{limit:.3f}", "-f", "wav", "-acodec", "pcm_s16le", "-y",
            os.path.abspath(out_wav)]


def decode_upload(source: str | Path, out_wav: str | Path, *, max_seconds: float,
                  cancelled: Callable[[], bool] | None = None) -> float:
    """Decode ``source`` to a 16 kHz mono WAV at idle priority; its length in seconds.
    Raises :class:`UnreadableAudio` for a file with no audio ffmpeg can decode and
    :class:`TooLong` for one longer than ``max_seconds`` (only a second past the cap is
    ever decoded)."""
    import wave

    out_wav = Path(out_wav)
    try:
        _run(convert_argv(source, out_wav, limit=max_seconds + 1.0), cancelled=cancelled,
             timeout=max(120.0, max_seconds), cwd=out_wav.parent)
    except RuntimeError as exc:
        raise UnreadableAudio(f"That isn't audio ffmpeg can read ({exc}).") from None
    try:
        with wave.open(str(out_wav)) as w:
            seconds = w.getnframes() / float(w.getframerate() or SAMPLE_RATE)
    except (OSError, EOFError, wave.Error) as exc:
        raise UnreadableAudio(f"That isn't audio ffmpeg can read ({exc}).") from None
    if seconds <= 0:
        raise UnreadableAudio("The file has no audio in it.")
    if seconds > max_seconds + 1e-3:
        raise TooLong(seconds, max_seconds)
    return round(seconds, 3)


def check_language(cfg: WhisperConfig, model: str, lang: str | None) -> str:
    """The language a run is told to hear: ``lang``, else the server's. An English-only
    model (``*.en``) hears only ``en``. Raises ValueError for anything else."""
    lang = (lang or cfg.language or "en").strip().lower()
    if not re.fullmatch(r"[a-z]{2,3}|auto", lang):
        raise ValueError(f"Not a language code: {lang!r} (use e.g. en).")
    if model.endswith(".en") and lang != "en":
        raise ValueError(f"The {model} model hears English only (lang=en).")
    return lang


def transcribe_words(wav: str | Path, start: float, end: float, *, cfg: WhisperConfig,
                     model: str, duration: float, workdir: str | Path,
                     cancelled: Callable[[], bool] | None = None) -> tuple[list[dict], str | None]:
    """One stretch of a 16 kHz WAV, heard with word timings (:func:`parse_whisper_words`):
    its cues in file time and the language whisper says it heard. ``CONTEXT`` either
    side is decoded and heard, and only the lines that belong in ``start..end`` kept, as
    :func:`transcribe_range` does."""
    model_path = cfg.model_path(model)
    lo = max(0.0, start - CONTEXT)
    hi = min(end + CONTEXT, duration)
    with tempfile.TemporaryDirectory(prefix="qc-stt-", dir=workdir) as tmp:
        tmp = os.path.abspath(tmp)
        piece = Path(tmp) / "a.wav"
        _run(extract_argv(wav, piece, start=lo, duration=hi - lo), cancelled=cancelled,
             timeout=600, cwd=tmp)
        if not piece.exists() or piece.stat().st_size <= 44:
            return [], None
        out = Path(tmp) / "out"
        _run(whisper_argv(cfg, model_path, piece, out, full=True),
             cancelled=cancelled, timeout=max(600.0, (hi - lo) * 20), cwd=tmp)
        try:
            data = json.loads(out.with_suffix(".json").read_text(encoding="utf-8",
                                                                 errors="replace"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"whisper-cli wrote no readable transcript: {exc}") from exc
    heard = (data.get("result") or {}).get("language") if isinstance(data, dict) else None
    return parse_whisper_words(data, offset=lo, keep=(start, end)), heard



# --- word times moved onto the audio's pauses -------------------------------------------
# whisper.cpp's token times put a word that follows a pause at the end of the word before
# it, and on film dialogue a whole phrase after a pause can come out up to a second early
# (a line's first words squeezed into the silence before it). The decoded audio says where
# the pauses really are: stretches at least PAUSE long that are near silence (SILENT_DB) or
# far below the speech around them (CLEAR_CONTRAST); a lull in music or steady noise isn't
# one. Each pause is matched to one gap between two words (or before the first,
# after the last), in order, the nearest within PAUSE_REACH and preferring a gap whisper
# itself marks (a new line, a comma or full stop). A matched pause ends the word before it
# where the pause starts and starts the word after it where the pause ends; the words in
# between keep whisper's proportions, stretched onto the audio between two pauses. Since
# whisper starts words on time or early, a pause never pulls a start more than START_EARLY
# earlier, and a word grows by WORD_GROW at most. Where the audio shows no clear pause
# nothing moves. Measured on six film and TV clips against their centre channel's speech:
# starts after a pause 0.14-0.33 s off on average before, 0.05-0.12 s after; a line's first
# word up to 1.1 s early before, within 0.06 s after (docs/API.md has the numbers).
ONSET_FRAME = 0.01  # seconds per energy frame
PAUSE = 0.2  # the shortest pause between words (seconds)
PAUSE_BLIP = 0.06  # a click shorter than this doesn't end a pause
PAUSE_CONTRAST = 15.0  # dB between the speech level and the floor, for a pause to be clear
SILENT_DB = -55.0  # a pause this quiet (dBFS, median) is clear whatever is around it
CLEAR_CONTRAST = 25.0  # else it must be this far (dB) below the speech level
PAUSE_LEVEL = 0.4  # quiet is below floor + this share of (speech level - floor)
PAUSE_WINDOW = 4.0  # seconds either side that set the local floor and speech level
PAUSE_REACH = 1.5  # the furthest a pause moves a word's edge (seconds)
START_EARLY = 0.15  # the most a pause moves a word's start earlier than whisper's (seconds)
WORD_GROW = 0.6  # the most a word grows (seconds)
STRETCH = 1.5  # words between two pauses stretch to at most this (+ 0.5 s) of whisper's span
_LINE_END = re.compile(r"[.!?…][\"')\]]*$|--$|—$")
_CLAUSE_END = re.compile(r"[,;:]$")


def _percentile(sorted_vals: list[float], q: float) -> float:
    return sorted_vals[min(len(sorted_vals) - 1, max(0, int(q * (len(sorted_vals) - 1))))]


def pauses(wav: str | Path, duration: float) -> list[Range]:
    """The clear pauses in a 16 kHz mono WAV: ``[(start, end)]`` of each stretch at least
    ``PAUSE`` long that is quiet against the speech around it. Empty where the audio
    gives no clear contrast (music, steady noise)."""
    import math

    energy, t0 = _wav_frames(Path(wav), 0.0, duration, ONSET_FRAME)
    if len(energy) < 3:
        return []
    # A little smoothing (30 ms) so a stop consonant's dip isn't read as quiet.
    smooth = [sum(energy[max(0, i - 1):i + 2]) / len(energy[max(0, i - 1):i + 2])
              for i in range(len(energy))]
    db = [10 * math.log10(max(e, 1.0) / 32768.0 ** 2) for e in smooth]
    # The local floor and speech level, per second, from the frames PAUSE_WINDOW around.
    per = int(round(1.0 / ONSET_FRAME))
    reach = int(round(PAUSE_WINDOW / ONSET_FRAME))
    thresholds: list[float | None] = []
    levels: list[float] = []
    for blk in range(0, len(db), per):
        vals = sorted(db[max(0, blk - reach):blk + per + reach])
        floor, speech = _percentile(vals, 0.1), _percentile(vals, 0.9)
        levels.append(speech)
        thresholds.append(floor + PAUSE_LEVEL * (speech - floor)
                          if speech - floor >= PAUSE_CONTRAST else None)
    quiet = [thresholds[i // per] is not None and db[i] < thresholds[i // per]
             for i in range(len(db))]
    # Runs of quiet, with clicks shorter than PAUSE_BLIP folded in.
    runs: list[list[int]] = []
    i = 0
    while i < len(quiet):
        if not quiet[i]:
            i += 1
            continue
        j = i
        while j < len(quiet) and quiet[j]:
            j += 1
        if runs and i - runs[-1][1] < PAUSE_BLIP / ONSET_FRAME:
            runs[-1][1] = j
        else:
            runs.append([i, j])
        i = j
    out: list[Range] = []
    for a, b in runs:
        if (b - a) * ONSET_FRAME < PAUSE - 1e-9:
            continue
        # Clear only near silence, or far below the speech: not a lull in music or noise.
        inside = _percentile(sorted(db[a:b]), 0.5)
        if inside <= SILENT_DB or levels[a // per] - inside >= CLEAR_CONTRAST:
            out.append((round(t0 + a * ONSET_FRAME, 3),
                        round(min(duration, t0 + b * ONSET_FRAME), 3)))
    return out


def _edge_bonus(words: list[dict], cue_of: list[int], b: int) -> float:
    """How strongly whisper itself marks a pause between word ``b - 1`` and word ``b``."""
    if b == 0 or b == len(words):
        return 0.0
    if cue_of[b] != cue_of[b - 1]:
        return 0.5
    prev = words[b - 1]["text"]
    if _LINE_END.search(prev):
        return 0.5
    if _CLAUSE_END.search(prev):
        return 0.3
    return 0.0


def _match_pauses(words: list[dict], cue_of: list[int],
                  found: list[Range]) -> dict[int, Range]:
    """Each pause matched to at most one word gap (``b``: between word ``b - 1`` and word
    ``b``), in order, maximising the summed closeness plus :func:`_edge_bonus`."""
    n, m = len(words), len(found)
    edges = []
    for b in range(n + 1):
        lo = words[b - 1]["end"] if b > 0 else words[0]["start"]
        hi = words[b]["start"] if b < n else words[-1]["end"]
        edges.append((min(lo, hi), max(lo, hi), _edge_bonus(words, cue_of, b)))

    def score(b: int, g: int) -> float:
        lo, hi, bonus = edges[b]
        gs, ge = found[g]
        d = max(0.0, gs - hi, lo - ge)
        # whisper starts a word on time or early, never clearly late
        if d > PAUSE_REACH or (b < n and ge < hi - START_EARLY):
            return -1.0
        return 1.0 - d / PAUSE_REACH + bonus

    # best[b][g]: the best score using gaps < b and pauses < g.
    best = [[0.0] * (m + 1) for _ in range(n + 2)]
    for b in range(n, -1, -1):
        for g in range(m - 1, -1, -1):
            s = score(b, g)
            take = s + best[b + 1][g + 1] if s > 0 else -1.0
            best[b][g] = max(best[b + 1][g], best[b][g + 1], take)
    out: dict[int, Range] = {}
    b = g = 0
    while b <= n and g < m:
        s = score(b, g)
        if s > 0 and abs(best[b][g] - (s + best[b + 1][g + 1])) < 1e-9:
            out[b] = found[g]
            b, g = b + 1, g + 1
        elif best[b][g] == best[b + 1][g]:
            b += 1
        else:
            g += 1
    return out


def refine_words(cues: list[dict], wav: str | Path, duration: float) -> list[dict]:
    """``cues`` (in order, each with ``words``) with their word times moved onto the
    audio's pauses (:func:`pauses`, :func:`_match_pauses`): a word after a pause starts
    where the pause ends, the word before it ends where the pause starts, and the words
    between two pauses keep whisper's proportions. Each cue then spans its first to its
    last word. Words stay in order and never overlap; with no clear pause, nothing moves."""
    words: list[dict] = []
    cue_of: list[int] = []
    for k, c in enumerate(cues):
        for w in c.get("words") or []:
            words.append(w)
            cue_of.append(k)
    if not words:
        return cues
    found = pauses(wav, duration)
    matched = _match_pauses(words, cue_of, found) if found else {}
    if not matched:
        return cues
    n = len(words)
    new: list[list[float]] = [[w["start"], w["end"]] for w in words]
    cuts = sorted(matched)
    # Spans of words between matched gaps: words lo..hi-1 sit between gap lo and gap hi.
    bounds = sorted(set([0, n] + cuts))
    for lo, hi in zip(bounds, bounds[1:]):
        if lo >= hi:
            continue
        x0, x1 = words[lo]["start"], words[hi - 1]["end"]
        y0 = matched[lo][1] if lo in matched else None
        y1 = matched[hi][0] if hi in matched else None
        if y0 is not None and y1 is not None and y1 - y0 > STRETCH * (x1 - x0) + 0.5:
            # Words stretched over far more audio than whisper heard them in: a pause the
            # line runs past (noise, someone else). Only its start is clear.
            y1 = None
        if y0 is None and y1 is None:
            continue
        if y0 is None:  # before the first matched pause: only the words up against it move
            limit = y1
            for i in range(hi - 1, lo - 1, -1):
                s0, e0 = words[i]["start"], words[i]["end"]
                e = y1 if i == hi - 1 else min(e0, limit)
                new[i] = [max(0.0, min(s0, e - (e0 - s0))), e]
                limit = new[i][0]
            continue
        if y1 is None:  # after the last: likewise
            limit = y0
            for i in range(lo, hi):
                s0, e0 = words[i]["start"], words[i]["end"]
                s = y0 if i == lo else max(s0, limit)
                new[i] = [s, min(duration, max(e0, s + (e0 - s0)))]
                limit = new[i][1]
            continue
        y1 = max(y1, y0)
        span = x1 - x0
        for i in range(lo, hi):
            if span > 1e-9:
                f = lambda t: y0 + (t - x0) * (y1 - y0) / span  # noqa: E731
                new[i] = [f(words[i]["start"]), f(words[i]["end"])]
            else:  # every word at one instant: share the stretch evenly
                k = (y1 - y0) / (hi - lo)
                new[i] = [y0 + (i - lo) * k, y0 + (i - lo + 1) * k]
    prev_end = 0.0
    for w, (s, e) in zip(words, new):
        s = min(max(s, prev_end, 0.0), duration)
        # A word grows by at most WORD_GROW: past that, the sound isn't clearly the word.
        e = min(max(e, s), s + (w["end"] - w["start"]) + WORD_GROW, duration)
        w["start"], w["end"] = round(s, 3), round(e, 3)
        prev_end = w["end"]
    for c in cues:
        ws = c.get("words") or []
        if ws:
            c["start"], c["end"] = ws[0]["start"], ws[-1]["end"]
    return cues


def transcribe_file(wav: str | Path, duration: float, *, cfg: WhisperConfig,
                    model: str | None = None, lang: str | None = None,
                    workdir: str | Path | None = None,
                    progress: Callable[[float, float], None] | None = None,
                    cancelled: Callable[[], bool] | None = None) -> dict:
    """Transcribe all of a 16 kHz mono WAV (:func:`decode_upload` made it): ``{cues,
    cues_source, duration}``, each cue ``{start, end, text, machine: true, words}`` in
    seconds inside the file, and ``cues_source`` ``{kind: "machine", engine, model,
    lang}``. Chunk by chunk (``progress(done, total)`` after each); raises
    :class:`Cancelled` when ``cancelled()`` turns true. No voice activity detection: a
    sample is short, and VAD drops sung lines (:func:`whisper_argv`). Word times are then
    moved onto the audio's pauses (:func:`refine_words`)."""
    model = model or cfg.default_model
    cfg.model_path(model)
    lang = check_language(cfg, model, lang)
    cfg = replace(cfg, language=lang)
    cues: list[dict] = []
    heard: str | None = None
    done = 0.0
    if progress:
        progress(0.0, duration)
    for s, e in chunks(0.0, duration):
        if cancelled is not None and cancelled():
            raise Cancelled()
        got, said = transcribe_words(wav, s, e, cfg=cfg, model=model, duration=duration,
                                     workdir=workdir or tempfile.gettempdir(),
                                     cancelled=cancelled)
        heard = heard or said
        cues.extend(got)
        done += e - s
        if progress:
            progress(done, duration)
    for c in cues:  # inside the file, always
        for x in (c, *c["words"]):
            x["start"] = round(min(max(x["start"], 0.0), duration), 3)
            x["end"] = round(min(max(x["end"], x["start"]), duration), 3)
    cues.sort(key=lambda c: (c["start"], c["end"]))
    refine_words(cues, wav, duration)
    return {"cues": cues,
            "cues_source": {"kind": MACHINE, "engine": ENGINE, "model": model,
                            "lang": heard if lang == "auto" and heard else lang},
            "duration": duration}


# --- the library sidecar ----------------------------------------------------------------


def machine_sidecar_path(media: str | Path, language: str = "en") -> Path:
    """Where a transcript copied to the library goes: ``<stem>.<lang>.whisper.srt`` next
    to the media. The ``whisper`` token marks it machine-made: Jellyfin shows it as its
    own subtitle track, and quipclipper never picks it as the file's subtitles."""
    media = Path(media)
    lang = re.sub(r"[^a-z]", "", (language or "en").lower())[:3] or "en"
    return media.with_name(f"{media.stem}.{lang}.{SIDECAR_TOKEN}.srt")


def find_machine_sidecars(media: str | Path, siblings: list[Path] | None = None) -> list[Path]:
    """The machine sidecars of ``media``: ``<stem>.<lang>.whisper.srt``/``.vtt`` (or
    ``<stem>.whisper.srt``, or Jellyfin's ``<stem>.<lang>.whisper.0.srt`` when the name was
    taken) next to it, nothing else. ``Show.Part2.en.whisper.srt`` is
    Show.Part2.mkv's, not Show.mkv's: reading or removing it as Show's would be wrong.
    ``siblings`` is the folder's listing (its subtitle files are enough) when the caller
    already has it."""
    media = Path(media)
    if siblings is None:
        try:
            siblings = list(media.parent.iterdir())
        except OSError:
            return []
    token = f".{SIDECAR_TOKEN}."
    siblings = [p for p in siblings if token in p.name.lower()]
    if not siblings:
        return []  # the common case, without compiling a pattern per file
    own = re.compile(re.escape(media.stem.lower()) + r"(\.[a-z]{1,3})?\."
                     + SIDECAR_TOKEN + r"(\.\d+)?\.(srt|vtt)")
    return sorted(p for p in siblings if own.fullmatch(p.name.lower()) and p.is_file())


def cues_to_srt(cues: list[Cue]) -> str:
    """SubRip text for ``cues`` (renumbered from 1)."""
    def ts(t: float) -> str:
        return format_timestamp(t).replace(".", ",")
    blocks = [f"{i}\n{ts(c.start)} --> {ts(max(c.end, c.start + 0.2))}\n{c.text}\n"
              for i, c in enumerate(cues, 1)]
    return "\n".join(blocks)


def cues_to_vtt(cues: list[Cue]) -> str:
    """WebVTT text for ``cues`` (machine lines exported as plain captions)."""
    blocks = [f"{format_timestamp(c.start)} --> {format_timestamp(max(c.end, c.start + 0.2))}\n"
              f"{c.text}\n" for c in cues]
    return "WEBVTT\n\n" + "\n".join(blocks)


def library_lines(real: list[Cue], machine: list[Cue]) -> list[Cue]:
    """What copying a transcript to the library writes: the machine lines the script
    shows as machine lines, i.e. none a subtitle line already has."""
    return [c for c in merge_cues(real, machine) if c.machine]


def write_sidecar(media: str | Path, cues: list[Cue], language: str = "en") -> Path:
    """Write ``cues`` as the machine sidecar next to ``media`` (atomic; replaces an
    older machine sidecar of the same name, never any other file)."""
    target = machine_sidecar_path(media, language)
    if not cues:
        raise ValueError("The transcript has no lines to copy.")
    # Mode 0o666 at creation, so the umask decides as for any new file here (os.umask()
    # to read it would change it for every thread of the server meanwhile).
    tmp = target.parent / f".qc-{secrets.token_hex(6)}.srt.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(cues_to_srt(cues))
        os.replace(tmp, target)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return target


def machine_cues(media: str | Path, store: TranscriptStore | None, *,
                 library: bool = True, stored: bool = True,
                 siblings: list[Path] | None = None) -> list[Cue]:
    """A file's machine lines: its stored transcript and/or the machine sidecars copied
    into the library next to it (read as machine lines, deduplicated). ``siblings``
    spares listing the folder (see :func:`find_machine_sidecars`)."""
    groups: list[list[Cue]] = []
    if stored and store is not None:
        t = store.load(media)
        if t is not None:
            groups.append(t.cues)
    if library:
        for p in find_machine_sidecars(media, siblings):
            with contextlib.suppress(OSError, ValueError, FileNotFoundError):
                groups.append([Cue(c.index, c.start, c.end, c.text, c.speaker, MACHINE)
                               for c in load_subtitles(p)])
    return dedupe_machine(*groups) if groups else []
