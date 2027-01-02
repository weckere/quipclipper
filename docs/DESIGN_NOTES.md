# QuipClipper — Design Notes & Rationale

This document records the significant design decisions made while building
QuipClipper, the alternatives considered, and why each choice was made. It is
organised by topic rather than chronologically. For usage see
[`MANUAL.md`](MANUAL.md).

A recurring theme: QuipClipper is built around the observation that **subtitles are a
free, accurate timecode index** for spoken dialogue, and that **lossless cutting**
of media is a solved problem if you respect codec constraints. Most decisions
follow from taking those two facts seriously.

---

## Contents

1. [Scope and overall approach](#1-scope-and-overall-approach)
2. [Language and libraries](#2-language-and-libraries)
3. [Lossless by default: stream copy](#3-lossless-by-default-stream-copy)
4. [The seek/keyframe model and ffmpeg flag ordering](#4-the-seekkeyframe-model-and-ffmpeg-flag-ordering)
5. [Container and extension selection](#5-container-and-extension-selection)
6. [Preserving all audio tracks and multichannel layouts](#6-preserving-all-audio-tracks-and-multichannel-layouts)
7. [Splitting surround sound](#7-splitting-surround-sound)
8. [Subtitles: preservation and alignment](#8-subtitles-preservation-and-alignment)
9. [The mkvmerge backend](#9-the-mkvmerge-backend)
10. [remux-first, the disk-space prompt, and MKV auto-skip](#10-remux-first-the-disk-space-prompt-and-mkv-auto-skip)
11. [Search ranking and span-variant collapse](#11-search-ranking-and-span-variant-collapse)
12. [The interactive picker](#12-the-interactive-picker)
13. [Automatic subtitle track selection (`best_track`)](#13-automatic-subtitle-track-selection-best_track)
14. [CLI and UX conventions](#14-cli-and-ux-conventions)
15. [Nix flake](#15-nix-flake)
16. [Testing strategy](#16-testing-strategy)
17. [Experimental: audio-only sources and EPUB3 media overlays](#17-experimental-audio-only-sources-and-epub3-media-overlays)
18. [The web app: one engine, CLI parity, the redesign](#18-the-web-app-one-engine-cli-parity-the-redesign)
19. [Releases and the version](#19-releases-and-the-version)
20. [References](#references)

---

## 1. Scope and overall approach

**Decision:** Build a single-purpose CLI that turns a remembered line of dialogue
into a clip, doing the least possible work to each media stream.

**Rationale:** The core insight is that subtitle files already contain
frame-relevant timestamps for every line of dialogue. That removes the hardest
part of "find the clip" — no audio fingerprinting, speech-to-text, or scene
detection is needed. Everything else is a thin orchestration layer over existing,
battle-tested tools (ffmpeg, mkvmerge). The design goal throughout was **fidelity
first**: never degrade the source unless explicitly asked.

**Alternatives considered:** A GUI/web app, or speech-to-text search of the audio
track. Both were rejected as far more work for no benefit when subtitles exist;
the project deliberately targets "any video that ships with subtitles."
(A web app was later added on top of the same engine — see
[`WEBAPP_PLAN.md`](WEBAPP_PLAN.md) and [section 18](#18-the-web-app-one-engine-cli-parity-the-redesign);
the CLI-first scoping here describes the original engine.)

---

## 2. Language and libraries

**Decision:** Python ≥ 3.10, with `pysubs2`, `rapidfuzz`, and `typer`.

- **Python** — best ecosystem for subtitle parsing, fuzzy matching and shelling
  out to media tools; easy to iterate on.
- **[`pysubs2`](https://github.com/tkarabela/pysubs2)** — one library that parses
  SubRip (`.srt`), WebVTT (`.vtt`), SubStation Alpha (`.ass`/`.ssa`) and MicroDVD
  (`.sub`) with a uniform API. Rationale: handling all common subtitle formats
  without writing parsers, and pysubs2 stores times in milliseconds with a simple
  model. Alternative `srt`/`webvtt-py` were narrower (single-format).
- **[`rapidfuzz`](https://github.com/rapidfuzz/RapidFuzz)** — fast C++-backed fuzzy
  string matching (MIT-licensed, unlike `fuzzywuzzy` which is GPL and slower). Its
  `ratio` scorer rates misspelled words and whole-line fit in dialogue search (see §11).
- **[`typer`](https://typer.tiangolo.com/)** — declarative CLI with type hints,
  automatic `--help`, and boolean `--flag/--no-flag` pairs. Rationale: minimal
  boilerplate for a CLI with many options; the `--x/--no-x` convention maps
  cleanly onto QuipClipper's many toggles.

**Layout:** `src/`-layout package with a `pyproject.toml` (hatchling backend) and a
`quipclipper` console-script entry point — standard, tooling-friendly Python packaging.

---

## 3. Lossless by default: stream copy

**Decision:** Default to lossless cutting via ffmpeg stream copy (`-c copy`); make
re-encoding opt-in (`--no-lossless`).

**Context / inspiration:** [LosslessCut](https://github.com/mifi/lossless-cut) is
the well-known GUI proof that the right way to cut media is to **copy the encoded
packets** rather than decode-and-re-encode. QuipClipper adopts the same philosophy on
the command line.

**Rationale:**
- **Quality** — a lossy source (AC3, AAC, H.264) must never be silently
  re-encoded; that compounds generation loss. With `-c copy` the exact bitstream
  is preserved.
- **Speed** — copying is I/O-bound and essentially instant versus real-time
  re-encoding.

**Clarification baked into the code and docs:** "lossless" here means *no
re-encode*. A lossy format stays lossy (the identical bitstream); it is not
converted to a so-called lossless audio format. This distinction is called out
explicitly because it is easy to conflate "lossless cut" with "lossless codec."

**Exceptions:** GIF is inherently a re-encode. `--no-lossless` exists for the cases
where a re-encode is actually wanted (frame-exact boundaries, or a portable format
like MP3/MP4).

*Update:* the video default later changed to a frame-exact re-encode (matching
the web app's Exact toggle); audio remains a lossless copy by default.
`--lossless` restores the stream-copy video cut.

---

## 4. The seek/keyframe model and ffmpeg flag ordering

**Decision:** Seek with `-ss` **before** `-i`, specify duration with `-t`, and add
`-avoid_negative_ts make_zero`. Accept that lossless cuts snap the start to the
nearest keyframe.

**Context:** ffmpeg's seeking semantics are notoriously subtle
([FFmpeg wiki: Seeking](https://trac.ffmpeg.org/wiki/Seeking)). `-ss` before `-i`
performs a fast input seek; `-ss` after `-i` is an accurate but slower
decode-and-discard seek. For stream copy you must land on a keyframe, because a
copied video stream cannot start mid-GOP and remain decodable.

**What was learned during development:** With `-c copy`, a copy can only begin at a
keyframe, so the output starts at the keyframe at or before the requested time and
runs to (requested start + duration). With ffmpeg the **end is exact**; the **start
may include a small keyframe lead-in**. This matches LosslessCut's behaviour and is documented
as a feature (a little extra lead-in before a line is usually welcome).

- `-t <duration>` is used rather than `-to <end>` because, combined with a
  pre-input `-ss`, duration is interpreted unambiguously relative to the seek.
- `-avoid_negative_ts make_zero` normalises the output so it starts cleanly at
  timestamp zero after the keyframe seek (otherwise a copied stream can carry a
  negative/again-offset start that confuses players).

**"Smart cut" (re-encoding only the lead-in GOP)** — LosslessCut offers this for
frame-exact lossless starts. It was deliberately **not** implemented: for dialogue
clips the lead-in is harmless, and `--no-lossless` already covers anyone who needs
exact boundaries. Adding partial re-encode/concat was judged not worth the
complexity.

---

## 5. Container and extension selection

**Decision:** When auto-naming a lossless audio clip, choose a container that can
hold the source codec without transcoding; fall back to Matroska when in doubt.

| Situation | Container | Why |
|---|---|---|
| Single audio stream, known codec | codec-matched (`.m4a`, `.ac3`, `.eac3`, `.opus`, `.flac`, …) | Portable, "natural" container for that codec. |
| Multiple audio streams | `.mka` | A single-codec container can't hold several streams; [Matroska](https://www.matroska.org/) holds any number of streams of any codec. |
| Video | `.mkv` | Holds video + all audio + subtitle tracks losslessly. |

**Rationale:** Stream copy only works if the destination container supports the
codec. Mapping codec → extension (e.g. AAC → `.m4a`, AC3 → `.ac3`) keeps single
files portable, while `.mka`/`.mkv` are the universal fallbacks. The audio codec is
discovered with `ffprobe`; if probing fails or the codec is unknown, `.mka` is the
safe default.

---

## 6. Preserving all audio tracks and multichannel layouts

**Decision:** Lossless audio maps **all** audio streams (`-map 0:a`) by default, not
just the first; lossless video maps all video, audio and subtitle tracks
(`-map 0:v? -map 0:a? -map 0:s?`).

**Context:** An early version mapped only `-map 0:a:0`, which silently dropped a
5.1 main track's companions (a stereo commentary, other-language dubs). This was a
real bug fixed after the requirement was clarified: *completely preserve the
original, including every track*.

**Rationale:**
- Channel layouts (5.1/7.1) live **inside** a stream, so `-c copy` preserves them
  automatically — no `-ac`/downmix is ever applied.
- Multiple audio *streams* must be mapped explicitly, or ffmpeg's default stream
  selection keeps only one.
- `--audio-track` lets the user narrow to specific streams by `a:N` index when they
  don't want all of them.

---

## 7. Splitting surround sound

**Decision:** Provide `--split-channels` that writes one file per channel group
(stereo pairs front/side/back, plus mono centre and LFE), in lossless WAV/FLAC by
default, with an opt-in `original` re-encode. `--include-lfe/--no-lfe` toggles LFE.

**The honest constraint:** Splitting **cannot be a stream copy**. Individual
channels can't be routed out of a compressed surround bitstream without decoding
it. This is a property of the codecs, not a QuipClipper limitation, and it is stated
plainly in the CLI note and the docs.

**Rationale for the format choices:**
- **WAV (`pcm_s24le`)** and **FLAC** are lossless *relative to the decoded audio* —
  the decoded PCM is written verbatim (WAV) or losslessly compressed (FLAC). 24-bit
  PCM avoids quantising below the decoder's output. This is what the user wants when
  they say "lossless split."
- **`original`** re-encodes back to the source codec for those who specifically
  need the original format; it is clearly marked as the only re-encoding path.

**Implementation:** Channels are routed with ffmpeg's `pan` filter using named
channels (`FL`, `FR`, `FC`, `LFE`, `SL`, `SR`, …). The channel names are derived
from the stream's `channel_layout` (probed via ffprobe) using a table of the common
layouts (`5.1`, `5.1(side)`, `7.1`, etc.), with a fall back keyed on channel count.
A two-stage seek (fast seek to just before the start, then an accurate trim) makes
the split sample-accurate, which is affordable because splitting re-encodes anyway.

**Output labels:** groups are named `front`, `center`, `lfe`, and the surround
pair(s). A 5.1 mix has a single surround pair (whether the layout calls it `side`
or `back`), so that one file is labelled `surround`; a 7.1 mix has both, kept
distinct as `side` and `back`. The web app's channel-group filter buckets all of
these into `center | front | surround | lfe` (`group_category`), so a user can
export, say, only centre + surround.

**Three distinct audio output modes.** It is worth being precise about how the
surround handling relates to the other audio paths, since they are easy to
conflate:

| Mode | What it does | Channels | When |
|---|---|---|---|
| **Passthrough** (`lossless=True`) | stream-copy (`-c copy`), every audio track kept | source layout, untouched | default; keeps the exact bitstream |
| **Full-mix WAV/FLAC** (`cut_clip(audio_codec=…)`) | decode **one** stream → `pcm_s24le`/`flac`, one file | **all channels kept** (5.1 → 5.1) | want an editable lossless file without the original codec |
| **Split channels** (`split_audio_channels`) | decode → one file per channel group | regrouped (stereo pairs + mono) | want the stems separately |

The full-mix path was added because the "WAV"/"FLAC" format options previously
fell through to the generic re-encode, which produces stereo MP3 — so there was no
way to get, say, a single 5.1 WAV. It is exposed as `--audio-format wav|flac` on
the CLI and the `audio_format` field of the web clip request (both feed
`cut_clip(audio_codec=…)`). WAV holds 5.1 fine: ffmpeg's `wav` muxer writes
`WAVE_FORMAT_EXTENSIBLE` with the channel mask, so `-c:a pcm_s24le` with **no**
`-ac` preserves the layout. The path maps exactly one audio stream (the first
selected, or `a:0`) because the WAV/FLAC containers hold a single stream; keeping
*all* tracks is the passthrough/`.mka` case. Like splitting, it is lossless only
*relative to the decode* — the source is decoded, then written verbatim (PCM) or
losslessly compressed (FLAC).

---

## 8. Subtitles: preservation and alignment

**Decision:** Always keep embedded subtitle tracks in lossless video clips, and
mux the *search* subtitle (sidecar/explicit) into the clip, aligned to the cut.
`--no-embed-subs` opts out.

**The hard part — alignment:** A first attempt added the sidecar `.srt` as a second
ffmpeg input with its own `-ss`. This produced **misaligned** subtitles: ffmpeg's
text-subtitle input seeking is unreliable (it kept lines from outside the range and
shifted times incorrectly), and the muxed stream picked up a multi-second offset.

**Resolution (ffmpeg backend):** Because QuipClipper has already parsed the cues, it
**renders its own clip-aligned SRT** in memory (the cues overlapping the window,
shifted to start at zero) and muxes that with no `-ss`. The key realisation was
that `-avoid_negative_ts make_zero` applies the **same global timestamp shift** to
the muxed subtitle as to the copied video, so generating the SRT relative to the
requested start (not the keyframe) keeps the two perfectly in sync — the keyframe
lead-in cancels out. This was verified by extracting both the preserved embedded
track and the muxed sidecar from a test clip and confirming identical timing.

**With mkvmerge** the problem disappears: a sidecar added as an extra input is
trimmed and time-shifted natively by `--split`, so QuipClipper just passes the file.

**Burned-in subtitles** (`burn_subs`, `--burn-subs`) are opt-in, since they need a
re-encode. The clip is the one the frame-exact re-encode makes (same H.264 settings, VAAPI
when present, AAC audio, MP4, same priority) with one filter added in front of the encoder.
The audio is not copied: copied packets would start up to a frame off the picture, and MP4
can't hold every source codec.

- *Which lines.* The ones search reads, machine lines included, which are also the clip's
  `cues`: whatever line someone found and clipped is the line they see. A source with no
  subtitles fails the job rather than giving a bare clip. A line is never found in an image
  track (PGS, VobSub), so those are not supported; they would need an overlay instead.
- *Timing.* As with the muxed SRT, the cues already parsed are written out shifted to the
  requested start (`render_clip_ass`). With `-ss` before `-i` the decoded frames count from
  there too. The `subtitles` filter reading the source itself would need the unshifted
  clock, and reads the whole file.
- *Style.* One plain style for every source, in three sizes, at the bottom or the top
  (`BurnStyle` in `burn.py`). Keeping an ASS track's own styles would need
  the raw track (the cache holds parsed text only) and its attached fonts.
- *Shape.* The text is sized to the picture as shown: pixel shape goes to the filter's
  `original_size`, and a picture taller than 4:3 is measured by its width.
- *Fonts.* libass draws nothing at all, without an error, when the system has no font. The
  Nix packages therefore set `FONTCONFIG_FILE` to the system's fonts plus DejaVu; in the
  Docker image Debian's fontconfig depends on DejaVu.
- *Edited lines* (D-207; `burn_lines`, `--burn-lines`) come whole, with their times, and
  stand in for the source's own. An edit that named the line it changes (by number or time)
  would need matching, which re-read subtitles, YouTube's rolling captions and two lines at
  one time all break. The clip's `cues` stay the source's: LeadStinger and search read those
  as what is said. What was drawn goes to `burned_lines`, and, like the size and the
  position, only when it was asked for. The `{cue}` of the clip's name stays the source's
  line too.
- *In the web app* the fields show the lines of the selection with its padding, by the
  script it already has, and the request carries them only once one was edited. Edits are
  kept by line while the file is open, so changing the selection or the track and coming
  back doesn't lose them, and **Save frame** uses them too.

**Still frames** (D-203; `clip.still`, `POST /api/clip/still`, `still.py`) are their own
action rather than a kind of clip: a still has one time and no range, padding, audio or
backend, so nearly every clip option would have to be refused. What they share is the job,
the naming template, the metadata sidecar and the clips library (kind `image`, an addition
to the listing's contract).

- *Which frame.* The one a player shows at that time: the last that starts at or before it.
  ffmpeg's `-ss` gives the first that starts at or after, usually the next one, so the seek
  goes just under one frame (by the average frame rate) further back. With a variable frame
  rate it can be a frame off. Up to a second past the last frame gives the last frame, which
  a player holds there.
- *The line.* Drawn by the same ASS file and filter as burned-in subtitles, after the picture
  has been brought to square pixels and RGB. With no line on screen at that time the job
  fails: a bare picture from someone who asked for the line would pass unnoticed.
- *Colours.* An untagged video of 720 lines or more is read as BT.709, as players do (ffmpeg
  assumes BT.601), and a JPEG is written in the BT.601 full range its readers assume. HDR
  isn't tone-mapped, as in a re-encoded clip.
- *The switch.* The web app has no second subtitle switch: **Burn in subtitles** covers the
  clip and the frame. So does **Crop**.

**Cropping** (D-204; `crop`, `crop_at`, `--crop`, `crop.py`) joins burn-in on the re-encode
path: opt-in, and refused with `lossless: true`.

- *Two strings, in percent.* `crop` is a ratio placed by `crop_at`, or a rectangle. Percentages
  of the picture as shown mean the same on any resolution, across a batch, and on the browser's
  preview, which may be scaled down; pixels wouldn't. `crop_at` counts in the room the box
  leaves, like CSS `object-position`, so 0 and 100 are the edges whatever the shape.
- *Order.* Square pixels, then the crop, then the subtitles, then the encoder (for a GIF: then
  its frame rate and width). Squaring first gives a DVD's crop the shape asked for even where
  the pixel shape is ignored; drawing after it lets `render_clip_ass` take the crop as its
  frame, so size, margins and line breaks fit it.
- *Even numbers.* Width, height and offsets are rounded to even ones: 4:2:0 video stores
  colour for two by two pixels. A ratio can be off by a pixel for it.
- *Audio-only sources are refused.* Burn-in is dropped when such a source is cut as audio; a
  crop asked for and silently not made would pass unnoticed. The 400 carries `code:
  "no_video"`, and a batch (`clip.batch`, the web app's bars) skips such a row, says so and
  cuts the rest: a folder search mixes films and podcasts, and one episode
  shouldn't stop it (D-208).
- *The box in the browser* does the same arithmetic (`cropBox` in `app.js`); a test runs both
  on the same cases.

**Resolution and quality** (D-209; `resolution`, `quality`, `encode.py`) are for a re-encoded
video clip only, and asking for either with `lossless: true` is refused, like a crop.

- *Today's settings are the default.* `balanced` is x264's own CRF 23 and VAAPI's QP 24, and with
  neither option (or `original` and `balanced`) the ffmpeg command is the one it always was; a
  test compares it word for word. `compact` and `sharp` are five steps either way, which halved
  and doubled the size in trials. The audio is the same in all three.
- *A box, not a height.* `720p` is what fits 1280×720, or 720×1280 for a tall picture. By height
  alone a 9:16 crop of a 1080p film (608×1080) would shrink for nothing; by the short side a
  2.39:1 film would come out 1720 wide. Nothing is enlarged.
- *Order.* Crop, scale, subtitles, encoder. The crop is in percent of the source, and what it
  leaves may fit already; the lines are drawn last, at the size they are seen at, so they
  are as sharp and as large in proportion as at full size. With VAAPI all of that runs on the
  CPU, which has the decoded picture anyway, and only the finished frame is uploaded: no
  `scale_vaapi`, and no reason to fall back to software.
- *GIFs and stills.* A GIF is always 480 pixels wide, so both are refused for it. A still takes
  `resolution`; a picture file has no such quality setting.

**The size estimate** (D-210; `clip.estimate`, `GET /api/clip/estimate`, `estimate.py`). A CRF
encode has no size until it is made. A table of bitrates would know nothing of the picture, and
a trial encode of a sample can take a slow server most of a minute for each change of an
option. But the source's encoder met the same picture, so the estimate reads the bitrate the
source has over the first ten seconds of the clip and scales it: to the power 0.6 (a generous
source doesn't make the clip as generous), by pixels to the power 0.8, by a factor of two per
quality step, and by how much its codec does with a bit; then it adds AAC's default rate for each audio
stream kept. The formula is in the module's docstring, its constants fitted to trial encodes of
eleven sources. On five others (1080p film with grain, 1080p HEVC at 4 Mbit/s, 720p, a DVD's
MPEG-2, flat graphics; 60 clips of 4 and 12 s) it gave 0.63 to 1.57 times the real size, 0.95 in
the middle. That is scenery and graphics, encoded in software: films with people in them weren't tried, and the factor for VAAPI
(1.5) is an assumption. Hence "about", two digits, and "half or double" wherever it is explained.

---

## 9. The mkvmerge backend

**Decision:** Use [MKVToolNix](https://mkvtoolnix.download/)'s `mkvmerge` as the
preferred backend for lossless audio/video cuts, falling back to ffmpeg when it is
absent.

**Rationale:** For Matroska (and, via mkvmerge's broad input support, many other
containers) `mkvmerge --split parts:START-END`
([mkvmerge docs](https://mkvtoolnix.download/doc/mkvmerge.html)) is an excellent
lossless splitter: it keeps every track, chapter and attachment, never re-encodes,
writes the output to the exact filename, and trims/shifts subtitles natively. For
**video** it can only end a kept range on a keyframe, so on a long-GOP source the clip
runs well past the cut (207d7c8: a 3 s line became 22 s): the `auto` backend (server and
CLI alike) uses it for lossless audio only and cuts lossless video with ffmpeg. During development it consistently
produced cleaner results than the ffmpeg copy path (correct start timestamps,
native subtitle handling, all tracks retained).

**Implementation details:**
- **Track-id mapping:** `mkvmerge -J` (JSON identification) lists tracks with global
  IDs and types. QuipClipper maps the user's ffmpeg-style `a:N` audio indices to
  mkvmerge global IDs by enumerating the audio tracks in order.
- **Selection flags:** `-a` (audio tracks), `-D`/`-S`/`-M`/`-B` (drop video /
  subtitles / attachments / buttons), `--no-chapters`. Audio-only output drops
  video and subtitles and writes `.mka`.
- **Output naming:** a single retained part is written to the given name; older
  mkvmerge versions append `-001`, which QuipClipper normalises by renaming.
- **Command construction is a pure function** (`build_mkvmerge_args`) so it can be
  unit-tested without invoking mkvmerge.

---

## 10. remux-first, the disk-space prompt, and MKV auto-skip

**Decision:** Cut sources **directly** by default. Offer `--remux-first` as an
opt-in for non-MKV sources that remuxes to a temporary MKV before cutting.
**MKV sources are always cut directly** regardless of the flag. Estimate the
scratch space and confirm before remuxing; `--yes` skips prompts.

**Rationale for changing the default (from on to off):**
- **Network sources** — remux-first copies the entire source to a temp file,
  which is prohibitively slow over network mounts (NAS, SMB, NFS). Since the
  mkvmerge backend now uses ffprobe to find the correct keyframe before the
  start time (see below), direct cuts are accurate enough for the vast
  majority of files. `--remux-first` remains available when maximum accuracy
  matters and the source is on local storage.
- **Accuracy** — normalising an arbitrary container into a clean MKV means the
  whole cut is done by mkvmerge, avoiding container-specific quirks. This is
  still the most accurate path, but it is now opt-in.
- **Don't waste work on MKV** — an `.mkv` is already a clean Matroska container, so
  remuxing it to another MKV gains nothing. Cutting MKV directly with mkvmerge
  is equally accurate. Hence the automatic skip
  (`do_remux = use_mkvmerge and remux_first and not is_matroska(source)`).
- **Disk safety** — because the temp file is roughly the size of the source, QuipClipper
  estimates it (`~source size + sidecars`, since a remux re-wraps without
  recompressing) and asks for confirmation. The temp file is created next to the
  output and deleted in a `finally` block so it is cleaned up even on error.

**Keyframe alignment fix:** mkvmerge's `--split parts:` can snap the start to the
*next* keyframe after the requested time, which may land after the dialogue. To
prevent this, `cut_with_mkvmerge` now uses ffprobe to find the last video keyframe
at or before the requested start and passes that to `--split parts:` instead. This
gives the same "keyframe lead-in" behaviour as ffmpeg's `-ss` before `-i`, ensuring
the clip always includes the requested content.

---

## 11. Search ranking and span-variant collapse

**Decision (D-041, 2026-10-23):** Score each candidate on words, so that **100 means
verbatim**; rank by score with a `ratio` tiebreaker; and **collapse overlapping
span-variants** so results never overlap.

**How a candidate is scored.** Query and line are normalised alike: markup (`<i>`,
`{\an8}`) dropped, case folded, apostrophes removed ("I'll" → "ill"), every other
non-word character (punctuation, `♪`, speaker dashes) a word break. Then:
- **100** when the query's words appear in the line as one contiguous run of whole
  words. "make it so" is verbatim in "Make it so, Number One." but not in "You make it
  sound…".
- **Up to 99** for the query's words in order with differences. Each line word is
  matched to query words exactly, or, for words of 3+ letters, at `fuzz.ratio` ≥ 80
  (one misheard or misspelled word), credited by that similarity. The best in-order
  run is rated with an F-measure weighted by word length: recall is the query weight
  matched, precision the matched weight over the line's words from the run's first
  match to its last. Beta 2 makes a missing query word cost more than an extra word
  in between ("Make it all so." 92, "Make it." 76).
- **Up to 75** for the query's words present in any order: 75 × the same F-measure, of
  the weight found over the window's words from the first word found to the last, so
  words scattered through a three-caption window of other talk score well under 60. A
  query word given twice is found once per time the window has it ("no no no" no longer
  scores 75 on "No."). Before splitting into words, text beyond ASCII is NFKC-normalised
  and combining marks (category M) count as part of their word, not as breaks: `\w`
  leaves them out, which split Devanagari or pointed Arabic words at every vowel sign.
  A folder search's query is capped at 300 characters (the in-order alignment is
  quadratic in its words) and returns the best 500 matches (review 2, SR-1/4/5/6).

**Why not the earlier scorers.** It used `max(partial_ratio, token_set_ratio)`.
`token_set_ratio` is 100 whenever one side's words are a subset of the other's, so
any line holding the query's words in any order scored 100 alongside the real line;
`partial_ratio` aligns the *shorter* string inside the longer, so a one-word caption
("HOT") scored 100 for a longer query ("tea earl grey hot"), and it matched inside
words ("make it so" in "make it sound"). On a home library, "make it so" had 315
hits at 100 across 1,278 files, most of them not the line.

**Cost.** Each cue is normalised once per search (not once per window), words are
matched against the query through a per-search memo, and a window is aligned only if
an upper bound from the query words it holds can reach `min_score`. A library-wide
search over 641k cues takes about 2 s on one core, down from about 8 s.

**Unspaced scripts.** A query in a script written without spaces (Chinese, Japanese,
Korean, Thai) is matched on characters: 100 when it is a substring, else
`partial_ratio` capped at 99.

**Multi-caption windows:** A spoken line is often split across two or three
captions, so the search scans not just single cues but sliding windows of
consecutive cues (up to `--max-span`), joining their text. This lets a sentence
split across captions match as one hit.

**The span-variant problem and its fix:** The window scan emits many overlapping
variants of every line (the cue alone, plus windows joining it with its
neighbours), which cluttered results and the picker. The fix collapses them: in
ranked order, a candidate is accepted only if its cue-index span does not overlap an
already-accepted one, yielding **one candidate per distinct region**.

Getting the *representative* right required a second insight. Several windows can
tie, e.g. the verbatim line alone and the line joined with its neighbour both score
100, so naively preferring the "tightest" span could pick the wrong one. The ranking
therefore adds a **`fuzz.ratio` tiebreaker** (`Match.fit`) among equal-scoring variants. `ratio` penalises both missing and extra
words, so it prefers the window whose *whole text* best matches the *whole query*:
a one-line query keeps its tight single cue, while a sentence split across captions
keeps the joined window. A `collapse_overlapping=False` switch preserves the old
behaviour for callers that want every variant.

**Folder and library search read indexed files only (D-042, 2026-10-23).** A folder
search used to stop after 500 media files (R3: one request must finish inside nginx's
600 s) and extracted the subtitles of any it reached that weren't cached. On a home library
(~33k media files, ~1k indexed) the walk never left `shows/`, so a library search
missed most indexed files and still ran ffmpeg mid-search. Now it searches every file
whose subtitles are cached and no others: extraction (1-9 s a file) belongs to the
folder's Index, and the response counts what it left out (`not_indexed`,
`books_not_searched`). Read-along books are left out of folder sweeps too: a book has
no index and parsing a home library's 31 took 30-40 s a search. To keep a sweep of ~70k files
quick on a FUSE mount, each folder is listed once (`scandir` file types, no stat per
file), each file gets only its own sidecars from that listing, the cache folder and
transcript store are listed once instead of stat-ed per file, the index check's stats
run in 8 threads, and the EPUB overlay check is cached per path and mtime. That made a
warm library search ~10 s with ~1k files indexed. With ~24k indexed it took minutes,
which is what D-125 below fixes.

**The library index is a job someone starts (D-043, 2026-10-23).** Indexing the rest of
the library is one background job (`POST /api/search/library/index`, `index.library`),
never started by a timer, a scan or a restart. It reads one file at a time, since the
media is on HDD pools whose schedulers ignore I/O classes and two readers would seek,
and runs every ffprobe and ffmpeg it starts through `quipclipper.idle` (`SCHED_IDLE`,
nice 19, idle I/O) via a per-thread `at_idle_priority()` context, so search requests
on other threads keep normal priority. The subtitle cache is its resume state: a rerun
skips files indexed and current or marked as having none. A full run on a home library is
about two days.

**A transcription outlives a restart (2026-12-29).** Jobs are in memory, and a whole-file
run takes hours, so every restart used to lose one. `stt_requests.RequestStore` writes each
item and folder request to the state dir before its job is queued and takes it out when the
job ends; a thread started with the server submits what is left through the endpoints' own
code, so the checks, the one-at-a-time pool, the idle priority and the test for an identical
job all apply. It is still only on request: nothing runs that a person didn't ask for.
What needed care:

- *Which endings count.* Done, failed, cancelled and dismissed take the record out, a cancel
  at once rather than when the job notices. A shutdown leaves it. A service manager may
  signal the whole service at once (systemd's default), so whisper dies of SIGTERM, and its
  job ends, before the server's own shutdown begins. The engine therefore raises
  `Terminated` for a child that ended on SIGTERM, and that keeps the record. SIGKILL (the
  kernel out of memory) is a plain failure.
- *A redo.* It ignores what the store has, so replaying it would start over, and Transcribe
  selection always is one. Its record notes what it has heard again, chunk by chunk, and
  the next run leaves that out while the store still has it.
- *Never a crash loop.* The record counts starts that ended in neither a shutdown nor a
  finished chunk; after three in a row the request is dropped.
- *Waiting.* Transcription switched off or missing its model, or an unmounted media root,
  may be a fault someone is about to fix, so those requests are kept, not dropped.

*Alternatives considered:* saving the whole job list, which would need every kind of job to
be resumable; dropping redos, which loses the commonest request; `KillMode=mixed` in the
NixOS module instead of `Terminated`, which only covers that install and makes a stop wait
for running clips.

**Other apps say when subtitles change (D-044, 2026-10-23).** `POST /api/index/file`
takes a media or subtitle path, or a Sonarr/Radarr webhook body, mapped through
`QC_PATH_MAP`. Files are queued once each and drained by one job in the library index's
single-worker pool, so a hook never adds a second reader; a running library run takes
them between its own files. `QC_HOOK_TOKEN` opens that route and nothing else, and the
password gate's `hook` login is refused everywhere else even when the server doesn't
know its token. The queue asks whether its job is still alive, so a job cancelled while
queued (or one that failed) never leaves later hooks waiting on it.

**Changed subtitles are noticed, never re-indexed on their own (D-045, 2026-10-23).** An
entry is keyed by its subtitle source's mtime, so a file with entries but none at the
current mtime is `changed`. Views note what they classify, and an hourly pass over the
roots does the same with listings and stats only. That pass runs in the web server's
process on a thread of its own, with only its I/O class lowered: at `SCHED_IDLE` the
kernel parks a thread that holds the interpreter lock, and every request thread waits
behind it (review 2 measured up to a second per request with the CPU busy). It waits
while a library run or re-index job is reading the disks, and treats an empty root (an
unmounted pool) as missing rather than as "nothing changed".

**A word index narrows a library search, without changing its results (D-125,
2026-11-19).** LineFinder (M27) speaks a line and plays it, so a whole-library search has
to answer in about a second. On a home library (~24k indexed files, ~15M cues) scoring
every cue cost ~9 ms a file, minutes in all, and listing ~40k media files and stat-ing
each one's subtitle source took another ~9 s. Three parts fix it:

- *An exact bound.* Unless a window holds the query verbatim, it scores at most
  `PHRASE_MAX * f_beta(coverage)` (§11 above), where coverage is the query's word weight
  found, each word credited by its similarity. Crediting every word that has any match as
  if it matched exactly can only raise that. So a window whose matched words weigh less
  than `coverage_needed(min_score)` of the query (55% at the default 60) cannot reach
  `min_score`. `candidate_regions` finds, with bit sets over cue positions, the windows of
  `max_span` cues that hold enough. Every smaller window that holds enough lies inside one
  of them. `search(regions=)` scores only those. This is a bound, not a heuristic: the
  results are the ones scoring every cue gives, `count` included. A misheard or missing
  word still matches, because the test is a share of the query's word weight and a word
  "within a typo" uses the scoring's own rule. Queries in scripts written without spaces
  are matched on characters, and skip the prefilter.
- *The line index* (`quipclipper_web.line_index`, `line_index.sqlite` beside the cache,
  Python's own `sqlite3`). `posting(word, entry)` is clustered by word, so a word's files
  are one range read. A word's cues are a bit set where the word is common in the file, a
  list of positions where it is rare. Typo matches are found by running rapidfuzz over the
  index's vocabulary, by word length. The unit is the cache entry, whose name hashes the
  path, the subtitle source's mtime and the track. An index entry therefore can't go stale:
  re-indexing writes a new entry, and the cache's sweep deletes the old one, which the
  `SubtitleCache` hooks pass on to the index. A rewrite of the same entry (`fresh=True`)
  replaces it. A thread started with the server backfills entries cached before the
  index existed. It reads the state dir only, lowers just its I/O class (the GIL, as
  D-045), and resumes after a restart: each entry records its cache file's mtime, and the
  backfill re-adds one that differs. Any SQLite error drops the index and the search
  scores every cue, so the index can make a search faster but never wrong.
- *A kept listing* (`quipclipper_web.folder_cache`). A folder set of 2000+ media files
  keeps its listing and its files' subtitle-source mtimes between searches, and refreshes
  both in the background once they are a minute old. Which cache entries exist is still
  read on every search, so a file indexed through QuipClipper shows up at once. Changes
  made outside it are seen after the next refresh. Validating each folder by its mtime
  was rejected: mergerfs reports one branch's folder mtime, so a file landing on another
  branch would never be seen.

The index also keeps each entry's cues packed (zlib), so a search builds only the cues
in its regions. Parsing a whole JSON entry for a few cues was most of the time left. One
`Prefilter` serves every file of a search, so each word's typo matches are worked out
once. That bound ignores word order and the words in between, which left lines of
common words slow (8-20 s): "may the force be with you" left ~150k cues to score for 235
real matches.

**Where the words are, and worker processes (D-126, 2026-11-19).** Three more parts:

- *A stretch bound.* Take any stretch of a window's words, from one matched word to
  another, and let `W` be the weight of the query words matched in it (each counted
  whole) and `E` the stretch's own weight. A run in order, or the any-order match, scores
  at most `PHRASE_MAX * f_beta = PHRASE_MAX (1 + B2) W / (B2 T + E)` over its stretch
  (`T` the query's weight). So a window reaches `min_score` only if it holds a stretch
  with `E <= PHRASE_MAX (1 + B2) W / min_score - B2 T`: the words must be there *and*
  close enough together. A word the query repeats counts once for each time the stretch
  has it. The index stores, for each word in each entry, every place it occurs (cue and
  character offset in the normalised cue), and each entry's cue starts. Then
  `stretch_regions` tests the stretches of the cues `candidate_regions` left, without
  reading any text. It is still exact: same lines, order and `count` as scoring every
  cue. On the library above it leaves 1.3k files and 6.9k cues for "may the force be with
  you", where the coverage bound left 15k and 150k. The new data is index format 2. An
  older file is dropped and rebuilt from the cached subtitles when the server starts,
  with progress in `GET /api/search/line-index`.
- *Worker processes.* What is left is pure Python per entry, and threads share one
  interpreter lock. So a search over 2000+ indexed entries is split by entry id into up
  to 4 ranges, each searched whole in a worker process (spawned, not forked, since the
  server's threads hold locks). Each worker has its own read-only connection. That
  measured 2.4x on the busy host. A worker that fails sends the search back to the
  server's own process.
- *A warm start.* When the server starts it lists the whole library (every root, as
  LineFinder and Whole library ask) and starts the workers, in the background. The
  first library search after a restart used to wait ~20 s for that.

**While the index is being built, and when the server stops (D-171, D-172, 2026-12-29).** The first
build on a big library takes minutes. A search then used to score every file the index
lacked. Each such search took minutes of pure Python, and the backfill gives up the
interpreter lock around every SQLite step and waits its turn to get it back, so a pile of
15 cut it from ~40 entries a second to ~6 a minute. Now:

- *A partial answer, said so.* A search with more than `WHOLE_MAX` (200) files to score
  whole leaves them out while the backfill runs, answers from the index, and counts them
  in `still_indexing` (with `capped`). With fewer it scores them, so a season or a small
  library is always searched whole. Rejected: queueing the full scans (the last of 15
  waits an hour, and the backfill waits with it), and refusing library searches until
  the index is ready (no answer, where a partial one often has the line).
- *Turns.* Searches that score any file line by line hold one semaphore meanwhile, so
  their number doesn't matter to the backfill.
- *Turns outside the build too* (2026-12-30). When the index has failed, and for a query in
  a script without spaces, a library search still scores everything, and nothing will make
  a second try complete, so leaving files out would only hide lines. Such a search (over
  `WHOLE_MAX` files) takes the same semaphore at any time. At most `WHOLE_SEARCHES` (4) are
  under way, the one scoring included; the next answers 503, since each waiting one
  keeps one of the server's request threads and enough of them would block every page.
- *Stopping.* uvicorn runs the app's shutdown only after every open request has ended,
  so a flag set there never reached a search that took 40 minutes. The app now chains a
  handler before uvicorn's for SIGTERM and SIGINT that sets `LineIndex.stopping`. The
  backfill ends after the entry it is on, a thread terminates the search workers (they only
  read), and running folder searches answer 503. `timeout_graceful_shutdown` (10 s) bounds
  whatever else is open, such as a paused video.
- *Nothing half done.* A backfill chunk (2000 entries) is staged, then moved in by one
  transaction. A stop during the move interrupts the statement (a SQLite progress handler)
  and rolls it back; after a kill, the WAL does the same. Either way the chunk's entries
  are missing from the index, the stage is emptied at the next start, and the backfill
  redoes them: at most one chunk, about a minute's work.

Rejected: stopping once the top results can't change (`count` needs every file's
matches), an index of adjacent word pairs (not exact: a line with short words in between
still scores 90+), threads (the interpreter lock), and per-word bit sets over the whole
library for the first bound (a faster fixed cost, but it needs segments merged in the
background to stay current with re-indexing).

Measured on that library, a copy of its state on the same host (6 cores, load 12-18),
warm: "may the force be with you" 15 s before, 1.8 s now; "you are gonna need a bigger
boat" 3-4 s, 1.3 s; "may the forks be with you" (misheard) 13-14 s, 1.7 s; a distinctive
line ("frankly my dear i don't give a damn") 2-5 s, 1.0-1.2 s; "i am your father" 20 s,
4.7 s (12.7k files really hold a match, and all of them are scored). The first search
after a restart, once the warm-up is done (~22 s after start): ~1.8 s. About 1 s of each
search is fixed: telling which of ~32k files are indexed, and looking up the words. The
index is ~1.7 GB (~70 KB a file), and rebuilding it took ~7.5 min.

---

## 12. The interactive picker

**Decision:** `--pick` lists the candidate matches and lets the user select **one or
more** (non-exclusive) to clip in a single run.

**Rationale:** A memorable line is frequently a recurring catchphrase. Forcing the
user to guess `--index` for each occurrence is poor UX; a multi-select picker lets
them grab every occurrence (or a chosen subset) at once. This composes naturally
with the non-overlapping search results (§11) — each picker entry is a distinct
place the line occurs.

**Design details:**
- Selection input is parsed from comma-separated indices, `all`, or an empty Enter
  (top match). It reads from stdin via the prompt, so piping a selection works in
  scripts and tests; an earlier `isatty()` gate was removed because it skipped the
  prompt for piped input.
- Duplicate indices are de-duplicated preserving order; out-of-range indices are
  rejected with a clear error.
- A single candidate is auto-selected (no pointless prompt).
- Each selection is auto-named by its timestamp so the files don't collide; `--out`
  is rejected with multiple selections because one path can't name many files.
- The cut dispatch is factored into one helper looped over the selected ranges, so
  single- and multi-clip paths share exactly one code path.

---

## 13. Automatic subtitle track selection (`best_track`)

**Decision:** When multiple embedded subtitle tracks exist and no `--track` is
given, auto-select the best dialogue track with a single scoring function,
`best_track()` in `subtitles.py`. The ranking is **English full dialogue >
English SDH > English forced**; an untagged language counts as English; ties
keep container order. SDH/forced are detected from ffprobe's
`hearing_impaired`/`forced` dispositions with a title-regex fallback.

**Evolution (three iterations):**
1. *Error out* — the original behaviour raised "choose one with `--track`",
   forcing a round-trip.
2. *Interactive prompt* — the CLI caught that error and presented a picker
   (`_pick_track`). Better for humans, but the web app couldn't use it, so the
   web frontend grew its own JS scoring — and the two **drifted**: the backend
   required an explicit `eng` language tag (erroring otherwise) while the
   frontend treated untagged tracks as English, so they disagreed on untagged
   releases.
3. *Score-based single source of truth (current)* — the engine's `best_track()`
   always returns a choice, `resolve_subtitles` reports which track it landed on
   (`ResolvedSubtitles.track`), and the web `/api/items` endpoint exposes it as
   `best_track` so the frontend preselects rather than recomputing. The CLI no
   longer prompts.

**Why image subtitles rank below every text track:** bitmap formats (PGS on
Blu-ray, VOBSUB on DVD) are *pictures* of text — ffmpeg can't turn them into
SRT/VTT without OCR, so they can't be searched, shown in the browser player, or
rendered in the script panel. `best_track` gives any image track a large
negative score (`is_text_subtitle` / `IMAGE_SUBTITLE_CODECS`), so a text track
always wins when one exists; an image track is chosen only when it is the *only*
option (and then extraction fails cleanly with "supply an .srt"). This was a real
bug: *The NeverEnding Story* ships one English `subrip` track plus eight PGS
tracks, and the old picker listed all nine — selecting a `.sup` track silently
showed nothing (HTTP 500). The web picker now filters image tracks out entirely
and notes how many were hidden.

**Why forced ranks below SDH:** forced tracks contain only the foreign-language
portions of a film — minimal dialogue — so for a dialogue-search tool they are
nearly useless. SDH adds sound descriptions to otherwise-complete dialogue,
making it the better fallback when no plain dialogue track exists.

**Why untagged counts as English:** single-language releases frequently ship
with no language metadata at all; treating "no tag" as "probably the release's
primary language" means those files resolve automatically instead of failing.

**Languages are compared by a table, not by prefix.** `lang_matches()` in `languages.py` is the
only comparison, for auto-selection, media links and Play on… alike. Prefix matching found `eng`
for `en` but not `spa` for `es` (nor `jpn`, `ger`, `zho`…), and took Estonian `est` for `es`. The
table holds every language with an ISO 639-1 code, with its 639-2/T, 639-2/B and 639-3 codes.

- *Unknown tags keep the prefix rule* (`english` for `en`), so nothing that isn't a listed code
  stopped matching.
- *Regions and scripts only order the matches.* A track of another region than the one asked for
  loses 40 points, one where only one side names a region 5: `zh-Hant` still beats `zh-Hans`
  when both are there, and `zh-Hans` beats another language when it isn't.
- *Jellyfin's codes vary*, by its source: a subtitle file's `.es.srt` becomes `spa`, but `.de.srt`
  `ger` in 10.10 and `deu` from 10.11, and `.pt-BR.srt` `pob`, then `pt-br`. An embedded track keeps
  the file's own tag. So a request can't be translated into "Jellyfin's code".
- *The web page has no table.* It sends the code it finds and the server compares.
- *A line's region goes along* (D-211). For a line found in `movie.pt-BR.srt`, Play on… sends
  `pt-br`, not `pt`, which a `movie.pt-PT.srt` beside it fits as well. The server finds the file
  again from the tag and matches Jellyfin's stream by file name, so it doesn't matter what Jellyfin
  calls it. Asked for a region, it also replaces a stream of the language that is already on but
  doesn't name that region; asked for a plain `pt`, it leaves any Portuguese on. Rejected: sending
  the sidecar's name, a field that play targets and media links would need too.

Rejected: a language package (pycountry, langcodes), a dependency for a list that hardly changes.

**Cache consequence:** because auto-selection is deterministic and shared, the
web subtitle cache can be **dual-keyed** — an extraction performed during folder
pre-indexing (auto-select) is also stored under the concrete track index the
item view will request, so indexing warms playback and the script view, not just
search.

**A search hit names its subtitles (D-181 to D-183, 2026-12-30).** The auto-selected entry's head
records what was selected (`from`: the track's number or the sidecar's name), and a hit
carries it as `source` with `track` or `sidecar`, so an app can turn on the very track the
line was found in. A field that doesn't apply is left out rather than null: a client that
reads a null number as 0 would turn on the first track.

- *Looked up after the search, for the hits returned only* (at most 500), from the cache
  entry's head. The line index doesn't store it, so its format is unchanged, and a hit is
  the same whichever path found it.
- *Entries from before* are worked out from what is at hand: a sidecar always wins
  auto-selection, so one there now, with the entry current, is the source. Otherwise the
  dual-keyed copy says which track it was: the one whose stored cues are byte-identical.
  Two identical copies, or none, leave the hit without the fields until the file is
  indexed again. It is not written into the entry: that would change the entry's mtime,
  which tells the line index to index it again. Rejected: probing each file (slow on a cold
  pool, and it says what would be chosen now, not what was) and re-extracting the library.
- *Kept in a side file* (`sub_sources.json` in the state dir, D-190). Reading a head per hit,
  and two whole entries for an older one, made the first search after every restart slow: 500
  hits opened 1,120 entries, one after the other. Each record holds its entry's mtime and
  counts only while that is the entry's. When the server starts, a background thread goes
  through the library's listing and works out what is missing, reading the cache folder
  only, so a line nobody searched for before is quick too; that is a full read of the older
  entries once, and a stat each after that. A search that gets there first looks up its
  missing ones in 8 threads. A source found from a sidecar is worked out each time: it opens
  nothing, and a sidecar can be renamed with its mtime, and so the entry, unchanged. On a
  generated library (8,000 files, 500 hits, 10 ms added to every open to stand for a slow
  disk) the first search went from 14.2 s to 0.7 s, or 2.1 s before the thread has been
  there, and later ones from 6.7 s to 0.4 s, nearly all of it the line search. Rejected:
  rewriting the older entries with their mtime put back, which rewrites most of the cache to
  save one small file, and hides a change from whatever goes by mtimes.

**Trade-off accepted:** the CLI lost its interactive prompt for the no-English
multi-track case; it now picks the top-scoring track and **echoes which track it
auto-selected** (`_resolve` reads `ResolvedSubtitles.track` and prints its
label). `--track N` remains the explicit override, and `quipclipper tracks`
lists the candidates. The old `_pick_track` prompt and its now-unreachable
`ValueError` recovery were removed (review finding R4).

---

## 14. CLI and UX conventions

- **Preview then confirm.** Before cutting, QuipClipper prints the selected match(es),
  the clip range, the mode (e.g. "lossless copy (mkvmerge)"), and any relevant
  notes, then asks "Proceed?". `--yes/-y` skips **all** prompts (including the remux
  disk-space confirmation) for scripting.
- **Boolean toggles** use typer's `--x/--no-x` style (`--lossless/--no-lossless`,
  `--remux-first/--no-remux-first`, `--chapters/--no-chapters`,
  `--embed-subs/--no-embed-subs`, `--include-lfe/--no-lfe`).
- **Clean errors, not tracebacks.** Missing tools (ffmpeg/ffprobe/mkvmerge), missing
  files, unknown layouts, bad track indices, image-subtitle extraction failures, and
  ffmpeg/mkvmerge failures are caught and printed as concise red messages with a
  non-zero exit code. Raw ffmpeg/mkvmerge stderr is suppressed when the error is
  already explained by QuipClipper's own message.
- **`tracks` shows selectable indices.** It groups streams by type and prints the
  `a:N`/`s:N` indices that feed `--audio-track`/`--track`, so the user can discover
  what to select.

---

## 15. Nix flake

**Decision:** Provide a `flake.nix` so QuipClipper can be installed declaratively
on NixOS or nix-darwin systems.

**Rationale:** A Nix flake makes QuipClipper a first-class package that can be
added as a flake input to a system configuration. The wrapper automatically
puts `ffmpeg` and `mkvmerge` on `PATH`, so the user never has to manage runtime
dependencies manually.

**Implementation:**
- `buildPythonApplication` with `pyproject = true` and a `hatchling` build
  system, matching the existing `pyproject.toml`.
- `makeWrapperArgs` prefixes `PATH` with `ffmpeg` and `mkvtoolnix-cli` so both
  backends are available without the user installing them separately.
- `pytestCheckHook` runs the test suite during the Nix build.
- A `devShells.default` provides a development environment with all
  dependencies and pytest. Its `PYTHONPATH` points at the checkout it was entered from
  (a clone or a worktree), so both test suites and `python -m quipclipper_web` run on the
  working tree with nothing installed.

- The version comes from `pyproject.toml` (`builtins.fromTOML`), not a literal
  (see [section 19](#19-releases-and-the-version)).

**Usage in a system config:**
```nix
inputs.quipclipper.url = "github:weckere/quipclipper";
# then add inputs.quipclipper.packages.${system}.default to packages
```

---

## 16. Testing strategy

**Decision:** Unit-test the pure logic exhaustively; verify the media integration
against real tools during development rather than mocking ffmpeg/mkvmerge.

**Rationale:** The risky, fiddly parts of QuipClipper are *decisions about command
construction and ranking*, not the act of running a subprocess. So:

- **Command builders are pure functions** (`_ffmpeg_args`, `build_mkvmerge_args`)
  returning argument lists, asserted against expected flags. This catches mistakes
  like mapping the wrong streams or using `-to` instead of `-t` without touching
  the filesystem.
- **Ranking, parsing and selection logic** (search scoring, span-variant collapse,
  channel grouping, extension selection, the clip-aligned SRT renderer, the picker's
  selection parser, track-id mapping, disk-size formatting) are all unit-tested.
- **Integration behaviour** (real stream copies, multichannel preservation,
  subtitle alignment, mkvmerge splits, remux-first, the channel split) was verified
  end-to-end against real `ffmpeg` and `mkvmerge` builds — e.g. confirming an AC3
  5.1 track survives a cut at the identical codec/bitrate/layout, and that a muxed
  sidecar lands at the same timing as the preserved embedded track.

This keeps the test suite fast and media-free while still having confidence the
real pipeline works.

**Tests and idle priority.** The suites run on busy machines (the Nix build is part of a
deploy), so no result may depend on how fast something ran. Transcription and the index run
ffmpeg, ffprobe and whisper-cli at idle priority (`quipclipper.idle`), where a process gets
next to no CPU while anything else wants it: on a loaded machine a test that waited 60 s for
a one-second fake transcription failed. So an autouse fixture in each `conftest.py` puts a
stand-in in place of the launcher: the same interpreter, import path, folder and `exec`, but
it leaves the priority alone and sets `QC_TEST_IDLE`, which a fake can record to show it was
started through the launcher. The launcher itself is tested in `tests/test_idle_subprocess.py`
under the `real_idle` marker, by reading the child's priority from outside: nothing waits for
an idle process to get anything done. Waits are on the thing itself; their time limit is
minutes long and only ends a hang. A fake that must still be running when the test looks is
held until the test lets it go, not slowed by a number of seconds.

The web suite's waits are in `web/backend/tests/waits.py`: `wait_job` (a job's status),
`wait_until` (anything else that can be looked at) and `PATIENCE`, the one limit, also for an
event, a thread or a child process. The `hold` fixture makes the events a fake blocks on; they
have no limit of their own, since one that lets go by itself after 5 s decides the result on a
slow machine, and the end of the test sets them all, so a failed test leaves nothing blocked.
A CLI command that follows a job looks again after 10 ms in tests, not after a second. A test
that patches what a job calls waits for the job inside the patch. A delay, a time limit or a
"now" of the app itself is one the tests can replace (a parameter, or a module attribute such
as `jellyfin_index._Timer` and `jellyfin._now`): the test runs a countdown down itself, and
gives a limit it isn't about `PATIENCE`.

*Alternative considered:* a switch in the launcher (an environment variable) that turns the
lowering off. Rejected: on a server, one stray variable would let whisper take the CPU that
playback needs.

---

## 17. Experimental: audio-only sources and EPUB3 media overlays

These are newer, still-being-shaken-out source classes (flagged experimental in
the README/manual). The common thread: QuipClipper's core is *cues → search →
cut a time range*, and anything that can be reduced to "(audio file, timed text)"
fits with little new machinery.

**Audio-only sources (podcasts, audiobooks).** A plain audio file (mp3/m4a/m4b/
flac/opus/…) with a **sidecar transcript** is a first-class source.

- *Detection is by extension, transcript-gated.* `AUDIO_EXTS` lists the
  containers; an audio file is only listed/indexed when `find_sidecar` finds a
  transcript next to it (there's nothing to extract embedded subs from). Video
  files still appear unconditionally.
- *Clips are forced to audio.* The web backend coerces a stray `kind="video"`
  request to audio by extension, and the CLI does the same — so batch export and
  scripts can't ask ffmpeg to map a non-existent video stream.
- *Cover art is not video.* Podcast mp3s embed cover art as an `attached_pic`
  mjpeg "video" stream; `list_streams` flags it so the frontend's primary-video
  check ignores it and the file is still treated as audio-only. (Found only by
  testing a real episode — a synthetic file wouldn't have surfaced it.)

**JSON transcripts.** `load_subtitles` routes `.json` to a tolerant parser
covering the shapes that exist in the wild — Podcast Namespace
(`segments[].startTime/endTime/body`), Whisper (`segments[].start/end/text`),
whisper.cpp (`transcription[].offsets` in ms) — rather than one rigid schema.
`.json` is lowest priority in `find_sidecar`, and yt-dlp's `*.info.json` metadata
is explicitly skipped so it isn't mistaken for a transcript.

**Speaker attribution.** `Cue.speaker` is populated from a WebVTT `<v Name>`
voice tag, a transcript `speaker` field, or a recurring `Name:` prefix.

- *Voice tags are recovered from the raw file* — pysubs2 silently strips `<v>`,
  so a raw scan maps each cue start to its speaker. (Validated against real
  Linux Unplugged VTT.)
- *The `Name:` prefix is recurrence-guarded* — only trusted when a name recurs
  (≥2 cues) or is ALL-CAPS, so a one-off "Wait:" in ordinary movie dialogue isn't
  mistaken for a speaker. (Validated: zero false positives on real SRTs.)

**EPUB3 media overlays (Storyteller audiobooks).** A synced EPUB3 bundles text +
narration + a SMIL map (each `<par>` ties a sentence to an audio clip) in one zip.

- *Detect by manifest, not name.* `is_media_overlay_epub` checks the OPF for a
  media-overlay declaration, because the file is named inconsistently
  (`<Title> (readaloud).epub` vs older `aligned/<Title>.epub`).
- *Model per-cue, not per-chapter.* Consecutive chapters often share one audio
  file as sub-ranges, and a chapter can span two files — so every cue carries its
  own `(audio member, start, end)`. This makes the *clip* path trivial (extract
  that one member, trim) and reduces the per-chapter-vs-whole-book question to a
  browse/UX choice rather than a data-model constraint. Whole-book concatenation
  was rejected: multi-GB temp audio, offset bookkeeping, and drift risk, for a
  whole-book search that the existing *folder* search already covers across
  chapters.
- *Extract on demand.* The engine cuts from real paths, so a matched line's audio
  member is copied out of the zip to a temp file, then handed to the normal
  `cut_clip` path. No whole-book unpack.
- *Engine + CLI first, then web.* The reader and CLI `search`/`clip` landed
  first (isolated, testable without the web plumbing). The **web** integration
  presents a book as a *folder of audio segments* (grouped by audio member,
  `<epub>#seg=N`) and reuses the whole audio-only player/script/clip path, so a
  chapter behaves like any other audio item. The clip naming template is fed a
  synthetic source so clips land under `<Book>/…_<Chapter>`.
- *No persistent copy of the audio.* The embedded audio is never cached to disk.
  Playback **streams the zip member directly** with HTTP Range support
  (`ZipExtFile` is seekable; chunked, ~constant memory); `item_info` is
  **synthesized** from the manifest + cue timings (no ffprobe, no file), so
  opening a chapter writes nothing. Only *clipping* needs a real seekable file —
  ffmpeg/mkvmerge can't read a zip member — so the member is extracted to a
  **temp that's deleted the moment the cut finishes**. Nothing accumulates.

---

## 18. The web app: one engine, CLI parity, the redesign

**One engine.** The web app (`web/backend`, FastAPI; `web/frontend`, plain HTML/CSS/JS
with no build step) calls the same `quipclipper` package as the CLI for parsing,
search, track selection, naming and cutting. Anything learned about media (keyframes,
layouts, subtitle tracks) is fixed once and both get it.

**Every web UI action is a CLI command.** `src/quipclipper/commands.py` is a registry
of commands, each with its HTTP endpoint, parameters and place in the web UI; the CLI
is built from it, and `docs/CLI.md` is generated from it. A parity test fails when an
API route, a request field, an `/api/` call in `app.js` or a web preference has no
command, so a new UI feature can't skip the CLI (and agents, which drive QuipClipper
through the CLI, get it too). Presentation-only preferences (theme, subtitle size) are
listed as exempt, with the reason.

*Alternative considered:* a separate, hand-written CLI for the server. Rejected: it
would drift from the UI, which is exactly what the parity test prevents.

**Guards against losing controls.** Every control that carries a command is marked
`data-action="<command id>"`; tests check that each command with a web UI entry keeps a
marked control and that every element id the script uses exists. A redesign can move
markup freely but can't silently drop an action.

**The redesign (M12).** The UI was rebuilt around a workspace (player, dialogue map,
transport and the Selection panel on the left, the script with its tabs on the right),
one search box whose scope chip replaces three separate search forms, and design tokens
(`tokens.css`, generated from a FigCraft collection) for dark and light themes. Amber is
the only accent and always means "the selection / the primary action"; blue marks the
playhead.

**Accessibility is tested, not just intended (M16).** `test_frontend_a11y.py` fails on
a control without hover text or an accessible name, and `test_frontend_contrast.py`
checks every token pair against WCAG 2.2 AA (4.5:1 for text, 3:1 for UI), in both themes
and the `prefers-contrast: more` palettes. axe-core runs were clean on every page; the set
editor (M28) had its own, in both themes, with a pad selected, unsaved changes, a conflict
and an empty set. axe-core isn't a dependency: run it by hand after a change of layout.

**Live regions are `aria-live` divs, not `role="status"`.** Orca's event spam filter drops a
text change that arrives within 0.1 s of the previous one of its kind from the same app, and
exempts only live regions it sees as sections (a `div` with `aria-live`); a `<p role="status">`
is an ATK status bar and gets filtered. A message set in the same tick as a list render (a
search's match count beside its results) is therefore silent in Orca unless the region is a
plain `aria-live` div, which every screen reader treats the same as `role="status"`.

**Pairing instead of a shared token.** LeadStinger used to connect with the server's one
`QC_API_TOKEN`, typed in by hand. Now an app asks for access (`POST /api/pair`, its name and
host, no secret), shows a 4-character code, and polls with a per-request secret; a person
compares the code with the banner in the web UI and clicks Allow; the poll collects a client
token made for that app, once. The secret only ever travels *from* the server. Client tokens
are stored as SHA-256 hashes and revoked one at a time; one can't approve, list or revoke
others, so a paired app can't mint more access. A request carries no authority until a
person approves it, so a stranger can at most add a pending row (5 at once, 10 a minute per
address, 10 minutes each). Behind the password gate nginx exempts exactly the two requests
an unapproved app needs, and lets client tokens through only after asking the backend
(`auth_request`), so an old backend that doesn't know client tokens fails closed.

*Alternatives considered:* a code typed into the other app (still typing a secret, and no
easier than comparing a code), trusting an app on first contact (no human check at all),
and putting the token in a link (links leak into histories and logs).

**Links name the address the browser used.** Send to LeadStinger needed `QC_PUBLIC_URL`, which
a fresh Docker install doesn't set, so the feature was off out of the box. Without it the
link now names the advertised URL, else the base URL the request reached the app at (from a
proxy's `X-Forwarded-*`, else the `Host` the bundled nginx passes on as `X-Quip-Host`). That
value comes from the request, so a client could make it say anything, but it only ever goes
back to that same client, in a link that LeadStinger asks about before trusting a server it
doesn't know. Deep links (Copy link), which are pasted to other people, still need
`QC_PUBLIC_URL`.

**LAN advertising is opt-in and lives outside the app.** `quipclipper-web advertise` is its
own process because in Docker it needs the host's network (multicast doesn't cross the
bridge) while the app stays on the bridge. It uses python-zeroconf, LGPL-2.1, as an installed
dependency (no code copied), which is compatible with QuipClipper's MIT licence; an Avahi
sidecar was the alternative, but it needs D-Bus and is heavier. The NixOS module uses the
host's Avahi instead. Advertising tells the whole LAN where QuipClipper is, so it is off by
default and the docs say tailnet-only installs must leave it off.

**Play targets: a paired app plays what it is sent, and learns nothing else** (M27). A TV
app should play a line someone found on their phone, in VLC, which Jellyfin can't drive. So
the TV app becomes a *play target*: it long-polls the server, the phone sends it a line
through the server, and the TV opens it itself. The security design came first:

- *Who may send to which target.* Any sender may send to any listening target: a person in
  the web UI or the CLI, `QC_API_TOKEN`, a full-access app, or an app paired with the
  `play.send` scope. Senders are trusted people's devices on the same server, the same trust
  Play on… already gives Jellyfin. `jellyfin.play` doesn't imply `play.send`: its banner
  promised Jellyfin devices only, and an existing token must not quietly gain more.
- *Who may be a target.* Only a paired app, with its own token (`play.receive` or full
  access), and only as itself: a target is the client record, its id the client's id, and
  its listing names what the person approved at pairing ("LineFinder on Living room TV")
  plus a player label it sends. A person's browser, the API token and a send-only app can't
  receive. The receive routes act on the token's own target only: there is no way to poll
  or answer for another app.
- *What a target learns.* `{id, path, at, subtitles, track, from}`: which library file, from
  when, and who sent it. No link and no token. The target fetches its own signed media link
  with its own `media.link` scope, exactly as when it picks a line itself, so a sender can't
  make it open anything its own token couldn't, and nothing the sender holds ever reaches
  the TV. The path is resolved under the media roots before anything is queued, so a target
  is never handed a path the server wouldn't serve.
- *What a sender learns.* The targets' names, and whether one took the request and what it
  reported (a short line of text the target writes, checked like a name: no control or
  invisible characters).
- *Bounded.* One pending request per target (a newer one replaces it, and the replaced
  sender is told). A request waits at most 10 s for the target's poll and is then dropped,
  never delivered late: a line that plays a minute after the phone gave up would be a
  surprise. A poll waits at most 25 s, well under the proxy's read timeout. 20 sends a minute
  per sender. A target is listed while a poll is open and 45 s after one ends, so a TV that
  went to sleep drops off the list on its own; `listening` in the list says whether a poll is
  open right now.
- *Delivered means a live connection took it.* A client that closes its connection (an app
  that was force-stopped) neither cancels the poll's handler nor makes the write fail:
  uvicorn drops the answer in silence. So the route watches the ASGI receive channel, and a
  poll whose client hung up ends at once and leaves the request for the app's next poll,
  within the send's 10 s. A device that loses power or its network closes nothing; there only
  the target's own report proves that the line arrived.
- *Revoked or re-paired.* Presence is in memory only; nothing is written beyond the client
  record pairing already keeps. Revoking the app ends its open poll (`401`) and removes it
  from the list at once; the listing and every send also check that the client is still
  paired, so a client removed any other way (a hand-edited `clients.json`) drops off too. A
  re-paired app is a new client with a new id: it becomes a new target on its first poll,
  and the old one is gone with the old token. A restart forgets every target until its
  next poll.

The long poll is an async route on asyncio primitives, so a waiting TV holds no threadpool
worker. *Alternatives considered:* the server pushing a signed link to the target (the
sender would then decide what the TV opens, and a link would sit in the request), a
WebSocket (a second protocol for nginx, the password gate and the apps, for no gain at this
rate), and the TV registering with an explicit call (a poll that is its own registration
can't leave a stale "listening" behind).

**The player's HLS starts at the line** (D-149). A file the browser can't play as it is
(AC3/E-AC3/DTS audio, a video codec that needs re-encoding, and every video on iOS) plays
through `GET /api/media/hls`. That used to be one ffmpeg from 0:00 into a growing playlist,
so a line 43 minutes in waited for 43 minutes of film to be transcoded (71 s for The
Mandalorian S02E01's line at 43:34, measured 2026-11-27). Now the playlist is a VOD playlist
of the whole file, known at once, and each fMP4 segment is cut by its own ffmpeg when the
player asks for it (`web/backend/quipclipper_web/hls_segments.py`), with the next two cut
ahead and the cuts kept on disk under the state dir, within a cap (below):

- *The grid* is 10 s segments laid through the line's keyframe (the start links' grid,
  D-137). With the video copied, segment `j` holds `[cut_j, cut_j+1)`, `cut` being the
  keyframe at or before each grid point; re-encoded (`venc=1`) or audio-only, the cuts are
  the grid points. The first segment loaded begins at its playlist time, so both players
  read the file's own time and subtitles need no shift.
- *Seamless audio.* An AAC encoder's first frame is priming and its last is padded, so
  segments encoded apart click at every join. Each cut decodes from 1 s earlier, at a point
  on the audio's 1024-sample frame grid, and a `noise` bitstream filter drops the encoded
  frames outside the cut: every segment's frames fall on one grid and abut exactly.
- *Timestamps.* `-copyts` keeps the file's times, `-use_editlist 0` keeps the video's
  presentation times (an edit list made them 0.1 s late), and `-output_ts_offset 10` keeps
  the first segment's decode times above zero. Every segment's `moov` is the same, so the
  first cut writes the one `init.mp4`.
- *Seeks.* The whole playlist is there from the start, so the frontend seeks anywhere at
  once (`seekPlayer` in `app.js`), with no waiting for a transcode to get there. Only a seek
  made early needs care. Before the element has metadata it can be lost or overwritten as the
  stream attaches, so it is made again on `loadedmetadata`. Before hls.js itself has loaded
  there is no stream yet, so the last such seek is where the stream (or the pipe, if hls.js
  can't be loaded) starts, ahead of the link's `t=`.
- *Why fMP4,* not MPEG-TS like the start links: Safari plays HEVC over HLS only in fMP4.

Measured on the production server against a real library (2026-11-27): the line's segment is ready
~1 s after the playlist is asked for (stream copy) and 1.4–3 s with `venc=1` (software
H.264); a seek elsewhere takes the same. hls.js puts the element's clock one B-frame delay
(~0.08 s) after the file's, as it maps its timeline from a segment's decode time.
*Alternatives considered:* keeping one encoder but starting it at the line and restarting
it on a far seek (the audio stays continuous, but the playlist must then match the encoder's
keyframe cuts or the frontend keep an offset), and MPEG-TS segments (no HEVC on iOS).

*Bounded on disk* (D-166, `web/backend/quipclipper_web/hls_cache.py`). A copied 4K film is tens of
GB of segments, so they are held to `QC_HLS_CACHE_MB` (10 GiB): after every cut, and every
10 minutes, the least recently used segments over the cap are removed, across all streams,
and so is all the media of a stream unused for 2 hours. Asking for a segment marks it and
the next two as used, and nothing used or written in the last 5 minutes is removed, so the
total can pass the cap by what is playing. The mark is made before the file is looked for,
under the lock the removal takes, so a request finds its segment or cuts it again. The
stream's small `plan.json` stays for a week, so a player paused for hours resumes instead of
getting a 404. *Alternatives considered:* only pruning idle streams on a timer (one long
film still fills the disk), removing whole streams by size (the one playing is usually the
big one), and keeping only a window behind the playhead (a seek back would always cut again,
with the disk empty).

**Hosted LeadStinger sets are LeadStinger's own set files, unpacked** (D-155, D-156,
`web/backend/quipclipper_web/sets.py`). Until M28 the link to LeadStinger went one way:
QuipClipper wrote a `.lsset` and LeadStinger imported it. Now the server keeps sets that
LeadStinger pulls and pushes on request (no live sync) and that an editor changes in place.
A hosted set is a `leadstinger-set` version 3 manifest holding **one** set, plus its media,
in `state_dir/sets/<id>/`, so the folder is itself a pack LeadStinger can read:

- *No model of a tile.* The server reads only the fields it must (the set's name and tiles,
  each tile's `file` and `picture`, `theme_file`, `format`, `version`) and stores the rest
  as it came. LeadStinger adds pad settings often; a server that parsed tiles into its own
  types would drop each new one on the next round trip.
- *Media by content.* Clips and pictures are `media/<sha256>.<ext>`: a client caches them
  by name across sets and revisions, a re-upload of the same clip costs nothing, and a name
  can be served `immutable`. Media no manifest names are pruned by the next manifest write,
  so the store needs no background collector.
- *One set per hosted set,* each with a revision: conflicts stay per board, not per
  library. A multi-set file is split.
- *Action targets across sets are links by id* (D-192, D-193, D-194,
  `setlinks.py`). A set file names a target by the set's and
  the tile's place in it, which means nothing once the sets stand alone and change on their
  own. So an upload turns such a target into `hosted_set` (the hosted set's id) and
  `hosted_tile`, matching a `hosted_id` written on the tile there, which moves with it in any
  editor that keeps unknown fields. `set` is 1, a place a one-set file doesn't have, so
  LeadStinger passes the target over instead of misreading it. LeadStinger drops the ids when
  it pushes a set back; they are put back on tiles with the same clip and title (its own rule
  for matching a pulled set), or a clip only one tile has. A target whose set or tile is gone
  stays, reported as gone: deleting a set changes no other set and makes no one's revision
  stale. A pad picked as a target in the set editor is given its id then (`POST
  …/tiles/{tile}/id`, D-202), also without a new revision: the id is nothing a person set, so
  no LeadStinger or open editor should be refused over it, and a write from a copy without it
  gets it back as above. The `ETag` does change, or a browser would keep the copy without it. The links are also what `lsset?linked=true` follows to write the sets back into one
  file, so uploaded files need no group of their own on the server.
- *A revision, not a lock.* Every manifest change adds 1; a writer names the revision it
  read (`base_revision`) and a stale one is a `409` carrying the current revision. Whole-set
  writes must name it; small ones may. `set.json` records the manifest's SHA-256, so a
  change cut short between the two files still reads as a new revision.
- *Untrusted zips.* An upload is never extracted by its entry names: only the files the
  manifest names are read, into hash-named files, and the bytes really unpacked count
  against `QC_SETS_MAX_MB`, so neither a path nor a zip bomb can reach past the set's own
  folder or the cap.

*Alternatives considered:* a server-side tile model (drops unknown fields), one media pool
shared by every set (dedupes across sets, but a delete must scan them all), a JSON
merge-patch of the manifest (arrays are replaced whole, so a tile can't be patched; an
editor sends the whole manifest instead), `If-Match` instead of `base_revision` (awkward
from the CLI), hosting a whole multi-set file as one unit, targets by place in the other
hosted set (every reorder there would have to rewrite this one), and a record of which sets
were uploaded together (one more thing to name, show and keep true, for what the links
already say).


**The set editor is a JavaScript board over the manifest, saved whole** (D-157,
`web/frontend/setgrid.js`, `src/quipclipper/setedit.py`). The web app edits a hosted set the
way LeadStinger arranges its own board, without a model of a tile:

- *LeadStinger's grid rules, ported.* Its `src/rows.rs` (derive, put, take, arrange: rows of
  pads, blank slots as `[row, slot]`, a row left without pads goes) is copied rule for rule
  into `setgrid.js` for the browser and `setedit.py` for `quipclipper sets.edit`; a test runs
  both on the same seeded edits and compares them, and Ctrl/⌘+arrow is LeadStinger's
  `row_move`.
- *Operations on the manifest as read.* Each change (move, blank, unblank, remove, set a
  field, a marker, a subtitle line, an action, a target, add, a new clip, rename) is a pure function from manifest to manifest that touches
  only its own fields, written as LeadStinger writes them (a default is left out); every
  other field goes back as it came. Two exceptions: an action tile's `targets` in its own set
  name tiles by place, so they are renumbered when tiles move; and a trim start moved into a
  `vamp` cuts the vamp there, because LeadStinger drops a vamp that begins before the trim
  when it reads the set.
- *A marker is changed by its place in the list.* The operations name a marker by its number
  in time order, as they name tiles, so names with spaces or digits need no quoting rules and
  a marker's unknown fields stay on it when it moves. The rules are LeadStinger's: time order,
  and no name twice whatever its case, since it finds a marker by name. A trim leaves markers
  alone (their times count from the file's start). The operations don't know the clip's
  length; the browser does, and refuses a time past it.
- *An action is LeadStinger's: one a pad, with a list of targets* (D-201). `action` changes what
  it does and `target` one place in its list, so unknown fields stay on both. Only a pad
  without a clip takes one, because LeadStinger refuses it on a tile that plays audio, and a
  new action pad is written as LeadStinger makes one (no clip, indigo, a 3 s fade). A target in
  another set is named by id, never by place: the pad may have moved by the time of Save. The
  browser and `sets.edit` ask the server for the id first; `sets.edit` only once every
  operation is known to apply, and not in a dry run.
- *A picture is LeadStinger's four fields* (D-205): `picture` and its layer, fit and opacity,
  which it writes with every picture and never without one, so adding one writes its defaults,
  replacing one keeps the settings and removing it takes all four. The browser decodes a file
  before it uploads it, as LeadStinger does, so a damaged one never replaces a good one. The
  board draws it under the title whichever its layer: the layer is relative to the waveform,
  which these pads don't draw.
- *Subtitles are edited by the line, with LeadStinger's marks* (D-206). Its editor keeps a
  line's own timing in `source_timing` at the first change, marks lines added there `added` and
  words placed by hand `aligned`, and takes `machine` off a retyped line; by those a later
  transcription or a new copy from the source leaves the work alone, so the operations write
  the same. Retyping with as many words as before keeps the word timings; otherwise they go, and
  LeadStinger spreads the words evenly. Moving a line's start or end takes its first or last word
  along, and is refused when that leaves the word no time; `at` moves the line and its words
  whole. Timing single words stays in LeadStinger, whose waveform lane and onset finder it needs.
  A text box for the whole pad was the alternative: it loses the timings and every line's other
  fields.
- *Pads are dragged by pointer events.* The browser's own drag and drop never starts from a
  touch, so mouse, pen and finger share one path, and `setgrid.js` `dropAt` turns a point on
  the drawn board into a place (a pure function, tested under node). A mouse drags after a
  few pixels; a finger or pen holds the pad for 450 ms first, the waveform's own long press,
  so a swipe over the pads still scrolls the page and a tap selects. A drag handle on each
  pad was the alternative: at phone width it takes room the title needs.
- *A title shrinks to its longest word.* `setgrid.js` `titleSize` is LeadStinger's rule (its
  D-217): the largest of a few sizes at which every word fits the pad, so lines turn between
  words, and only a word too long at the smallest one breaks. Below 480 px the board also
  runs to the screen's edges. A row stays a row: a four-wide phone layout would show pads in
  other rows than LeadStinger does (and drag them there), and an ellipsis hides the end that
  tells two titles apart.
- *An explicit Save, local undo.* Changes collect in the browser, with undo and redo over
  all of them, and Save writes the whole manifest naming the revision it was read at. A
  `409` writes nothing and lists the unsaved changes; the user reloads theirs, saves over
  it, or keeps editing. A save per change would bump the revision on every drag (each one
  a chance to collide with a LeadStinger push) and leave undo with nothing to step back
  through.
- *New clips upload at once, but count only at Save.* `POST …/media` doesn't change the
  revision; the manifest that names the clip is written at Save. A clip another writer's
  save pruned meanwhile is sent again from the browser's copy.
- *Audition in the browser.* Web Audio plays a pad's trimmed span at its volume and gain,
  with LeadStinger's default (gentle, t²) fade curve; media are cached by name, since a name
  never changes what it holds.

*Alternatives considered:* a wasm build of LeadStinger's UI (JavaScript was chosen), save on
every change, a server-side `move`/`trim` API (more routes for what one manifest write does),
and a CLI made of many small commands instead of one `sets.edit` with the editor's own
operations.
---

## 19. Releases and the version

**Decision:** one version source (`pyproject.toml`), a `dev` branch for work, and
`main` moved only by `scripts/release.sh` at a tagged release.

- The Python packages read their installed metadata (`importlib.metadata`), falling
  back to the checkout's `pyproject.toml`; the Nix packages read it with
  `builtins.fromTOML`. `web/backend/pyproject.toml` stays a copy because the backend is
  built from its own directory (Docker, Nix); `tests/test_version.py` fails if any copy
  disagrees.
- `CHANGELOG.md` gets an Unreleased line with each behaviour change; the release script
  dates that section, and the tag's workflow publishes it as the GitHub Release notes
  next to the GHCR images (`X.Y.Z`, `X.Y`, `latest`).
- `main` is the repository's default branch, so `github:weckere/quipclipper` and a
  visitor's clone get the latest release; `dev` is for those who want work in progress.

*Alternative considered:* a version derived from git tags (setuptools-scm, hatch-vcs).
Rejected: the Nix builds see a source tree without `.git`, and a tag-derived version
can't be read with `builtins.fromTOML`.

---

## References

- **LosslessCut** — lossless media cutting via stream copy; the model for QuipClipper's
  default behaviour. <https://github.com/mifi/lossless-cut>
- **FFmpeg — Seeking** — `-ss` before vs. after `-i`, accurate vs. fast seeks.
  <https://trac.ffmpeg.org/wiki/Seeking>
- **FFmpeg documentation** — `-c copy`, `-map`, `-t`, `-avoid_negative_ts`, the
  `pan` and `channelsplit` filters. <https://ffmpeg.org/ffmpeg.html>,
  <https://ffmpeg.org/ffmpeg-filters.html>
- **MKVToolNix — `mkvmerge`** — `--split parts:`, track selection, `-J`
  identification. <https://mkvtoolnix.download/doc/mkvmerge.html>
- **Matroska** — the container used for multi-stream lossless output.
  <https://www.matroska.org/>
- **RapidFuzz** — `partial_ratio`, `token_set_ratio`, `ratio` scorers.
  <https://github.com/rapidfuzz/RapidFuzz>
- **pysubs2** — multi-format subtitle parsing. <https://github.com/tkarabela/pysubs2>
- **Typer** — the CLI framework. <https://typer.tiangolo.com/>
