# QuipClipper Web API

The QuipClipper web app is backed by a plain HTTP+JSON API — the same one the
browser UI runs on. It's designed to be driven by agents and scripts, not just
the frontend: browse the library, search dialogue, cut clips, and download them,
all over HTTP.

- **Base URL:** wherever the app is served, e.g. `http://mediabox:8896`. All
  endpoints are under `/api/`.
- **Format:** requests and responses are JSON (file downloads stream bytes).
  Errors are `{"detail": "..."}` with a 4xx/5xx status; a request that fails
  validation (a 422 from a parameter's limits) has `detail` as a list of
  `{loc, msg, type}` field errors instead.
- **Times** are seconds (floats); `*_ts` fields are `HH:MM:SS.mmm` strings.
- **Paths** are in-container paths under a configured media root
  (`QC_MEDIA_ROOTS`), e.g. `/media/movies/Heat (1995)/Heat.mkv` — exactly the
  `path` values that `/api/library/browse` returns.

## Authentication

The backend itself has no login; access is controlled at two layers.

**1. The gate (nginx).** When `QC_PASSWORD` is set the whole site is behind HTTP
basic auth. A programmatic client gets through it in one of two ways:

- **API token as the basic-auth password** (recommended, one secret):
  set `QC_API_TOKEN`, then `curl -u api:<token>`. nginx accepts the built-in
  `api` user and the backend recognises the token.
- **A normal basic-auth user** (`-u quip:<password>`) plus the token as
  `X-API-Key`, if you'd rather not use the `api` user. (Not `Bearer`: the gate
  needs the `Authorization` header for its own basic auth.)

If `QC_PASSWORD` is unset the site is open and no basic auth is needed.

A **hook token** (`QC_HOOK_TOKEN`) is a low-privilege token for the
[re-index hooks](#re-index-hooks) (Bazarr, Sonarr, Radarr): the backend accepts it as
`X-API-Key`, `Bearer` or a Basic password, but only on `/api/index/file`. Behind the password
gate send it as `-u hook:<token>`; the gate's `hook` login knows only the first of several
tokens.

**2. Token identification (backend).** Present `QC_API_TOKEN` as **any** of:

| Method | Header / form |
|---|---|
| API key header | `X-API-Key: <token>` |
| Bearer token | `Authorization: Bearer <token>` |
| Basic password | `Authorization: Basic base64(api:<token>)` (i.e. `-u api:<token>`) |

A recognised token marks the request as a **machine client**, which **exempts it
from the CSRF header** below. An *explicit* but wrong `X-API-Key`/`Bearer` is
rejected with `401`. Set several comma-separated tokens for rotation
(`QC_API_TOKEN=old,new`); the backend accepts all of them, but the gate's `api`
basic-auth user knows only the first, so behind the gate send a later one as
`X-API-Key` with a normal user.

**Client tokens (paired apps).** An app such as LeadStinger can [pair](#pairing) instead of
being handed `QC_API_TOKEN`: a person approves it, and it gets a client token of its own,
`qcc_` and 43 URL-safe characters. A client token is accepted wherever `QC_API_TOKEN` is
(`X-API-Key`, `Bearer`, or the Basic password of the `api` user) and marks a machine client
in the same way, **even when no `QC_API_TOKEN` is set**. An explicit (`X-API-Key` /
`Bearer`) `qcc_…` value that isn't a current client token is rejected with `401`, so an app
learns that it was revoked. A client token can't approve, deny or list pairing requests, or
list or revoke clients (`403`). Behind the password gate, nginx lets a request with a client
token in `X-API-Key` or `Bearer` through after asking the backend whether it is current
(`GET /api/clients/check`); the gate's `api` login still knows only `QC_API_TOKEN`. An app
that paired with [scopes](#scopes) (the Jellyfin plugin) gets a token that opens only those
scopes' routes; any other route answers `403`. The gate names the request it asks about
(`X-Original-Method`, `X-Original-URI`), so a scoped token gets `401` there for anything its
scopes don't open, including the finished clips nginx serves itself (`/clips/`).

**CSRF header (browser clients only).** State-changing requests
(`POST`/`PUT`/`PATCH`/`DELETE`) that are **not** token-authenticated must carry
`X-Quipclipper: 1`. This stops a malicious web page from riding your cached
basic-auth cookie. **If you authenticate with an API token you don't need it** —
tokens are the intended path for scripts.

**Proxy secret (optional).** If `QC_PROXY_SECRET` is set, nginx injects it and
the backend refuses any request that arrives without it (except `/api/health`).
It's a transport gate between nginx and the backend; normal clients going through
nginx never see it. Direct-to-backend clients must send
`X-Quip-Proxy-Secret: <secret>`.

## Interactive & machine-readable docs

FastAPI publishes the live schema, served behind the same gate:

- `GET /openapi.json` — the OpenAPI 3 contract (feed this to an agent/codegen).
- `GET /docs` — Swagger UI. `GET /redoc` — ReDoc.

## Endpoint reference

### Library & items
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/library/roots` | List configured media roots. |
| GET | `/api/library/browse?path=` | List a folder (or an EPUB book's segments). Omit `path` for the roots. |
| GET | `/api/library/search?query=&path=` | Filename search across the library (or under `path`). |
| GET | `/api/items?path=&langs=` | Probe one media item: streams, duration, subtitle tracks. Each audio stream with a recognised layout lists its `groups` and `channel_choices` (`[{value, label}]`: `whole`, the groups, then single channels; stereo gives Both, Left, Right). A library video with a YouTube id also carries `backfill_writable`, `metadata_missing` (the metadata sidecar names it lacks) and, when it has no subtitles, `youtube_id`. |
| GET | `/api/items/link?path=&at=&sel=&track=` | A [deep link](#deep-links) that opens the file in the web app at `at` seconds with `sel` (`START-END`) selected: `{path, at, sel, track, link}`. 503 without `QC_PUBLIC_URL`; the path is checked like `/api/items` (403 outside the roots, 404 missing). |
| GET | `/api/items/peaks?path=&start=&end=&bins=&audio=&chan=&keyframes=` | [Waveform](#waveform-peaks-and-snap) peaks of `start..end` on audio stream `a:audio` (just the channels `chan` picks), mixed to mono. 202 while the overview of a long span is still being built. |
| GET | `/api/items/snap?path=&t=&mode=&radius=&db=&audio=&chan=` | The nearest zero crossing (`mode=zero`) or quiet point (`mode=silence`) to `t` in the channels `chan` picks: where a cut starts cleanly. |
| GET | `/api/items/subtitles?path=&track=&offset=&fmt=&machine=` | Subtitles as WebVTT (`fmt=vtt`, default — the player's captions) or JSON cues `{start, end, text, speaker, source}` (`fmt=json` — what the script view uses). `source` is `"machine"` for a [machine transcript](#machine-transcription) line, else null. `machine=include` (default) mixes them in, `exclude` leaves them out, `only` gives them alone. The captions carry only machine lines copied into the library, as `<c.machine>≈ …</c>`. |
| POST | `/api/items/subtitles/reindex?path=` | Rebuild the subtitle cache for one file. |
| POST | `/api/media/fetch-subs?path=` | Backfill one YouTube-sourced library video's subtitles (async job — poll `job_id`). The video's id is read from its `[<id>]` filename or a sibling `.info.json`; a `.vtt` sidecar is written next to it. 400 = no id found or the folder is read-only (needs `writableMediaRoots`). Job `progress` ends `ok`/`skipped`/`none`. |
| POST | `/api/search/folder/fetch-subs?path=` | Backfill every id'd, subtitle-less YouTube video in a folder (async job with `progress`; cancellable via `DELETE /api/jobs/{id}`). Skips videos that already have subtitles. `{job_id: null, candidates: 0}` = nothing to do. 400 = read-only folder. |
| POST | `/api/media/fetch-metadata?path=` | Backfill one YouTube-sourced library video's missing metadata sidecars without downloading the video again (async job — poll `job_id`): `<stem>-thumb.jpg`, `<stem>.info.json`, `<stem>.description`, `<stem>.nfo`. Existing sidecars (a plain `<stem>.jpg` counts as the thumbnail) are never overwritten. Same id rule and 400s as `fetch-subs`. Job `progress` ends `ok`/`skipped`/`none`; `result.written` lists the files written. |
| POST | `/api/search/folder/fetch-metadata?path=` | The same for every id'd video in a folder that lacks any of them (async job with `progress`; cancellable via `DELETE /api/jobs/{id}`). `{job_id: null, candidates: 0}` = nothing to do. 400 = read-only folder. |

`/api/library/browse` entries are `{name, path, is_dir, is_video, is_audio, is_book,
has_sidecar, has_transcript, index_state}` (plus `jellyfin` when Jellyfin knows the file).
`index_state` is the file's place in the dialogue index (the subtitle cache that
`/api/search/folder/index` fills): `"indexed"` (its subtitles are cached and current, so a
search reads them without extracting anything), `"no_subs"` (indexing found no text
subtitles: no sidecar, no text track) or `"not_indexed"` (not yet, or the subtitles changed
since). It is `null` for folders, books and the roots, and `/api/library/search` and the
YouTube folder leave it out. Working it out costs one stat per file; the folder is listed once.

Both backfill endpoints appear in the UI only for YouTube-sourced videos in
**writable** roots. `/api/items` flags such a file with `youtube_id` and
`backfill_writable: true` so the frontend can offer the action.

### Waveform: peaks and snap

`/api/items/peaks` and `/api/items/snap` take a library file, a `yt:<id>` ref (the download
when there is one, else the resolved stream) or an `<epub>#seg=N` segment, with the same
path checks as `/api/items` (403 outside the roots, 404 missing, 422 with no such audio
stream). Both decode with ffmpeg, seeking the way a clip cut does, so a time here is a time
in the clip.

`chan` is the Channels picker's value (an audio stream's `channel_choices` in
`GET /api/items`): `whole` (the default: every channel), a group (`front`, `back`, `side`,
`center`, `lfe`, `surround`) or one channel (`FL`, `FR`, `FC`, `LFE`, `BL`, …). The decode
keeps just those channels with the `pan` filter playback and clips use, then mixes them to
mono, so the drawing and a snap are of what you hear. Each selection has its own overview
(built on demand, 202 while it builds). A channel the stream doesn't have, or one asked of
a `yt:` stream or an EPUB segment, is **400**.

**Peaks** (`bins` 1–8192, default 1000; `end` defaults to the end of the file) returns
`{path, start, end, bins, audio, duration, rate, source, kind, data, peak, overview}`:

- `source: "overview"`: from a peak pyramid built once per file, audio stream, `chan` and mtime in the
  background (8 kHz mono, 20 ms buckets of min/max, cached in the state dir as
  `peaks/*.qcpk`, about 1.4 MB per 2-hour film, 512 MB kept in all). It serves spans over 2
  minutes, and, once built, shorter ones zoomed out to 40 ms or more per bin (`rate` is
  then 8000). Until then such a request answers **202** with
  `kind: "pending"` and `overview: {state, progress}` (`queued`, `building`, `error`).
- `source: "detail"`: a decode of just the span, for spans up to 2 minutes, at the stream's
  own rate (capped at 48 kHz) up to 15 s and 16 kHz beyond.
- `kind: "peaks"`: `data` is base64 little-endian int16, `bins` interleaved (min, max) pairs
  (full scale ±32768). `kind: "samples"`: zoomed past one sample per bin, `data` is the raw
  mono samples, `count` of them, the first at `t0`, `rate` apart. Detail decodes and snaps
  are *anchored*: they seek to a whole 10 s mark less 1 s before the span and count samples
  from there, as an exact (re-encoded) clip cut does, so the drawing, `snapped` and the
  cut agree on the sample even where `-ss` alone wouldn't (DTS in Matroska carries
  timestamps too coarse for it). `t0` is the sample nearest `start`. Sample 0 of a
  decode is at its file time even when the audio stream starts later than the video.
- `peak`: the largest sample in the file (from the overview), else in the span.
- `keyframes=true` (video, spans up to 60 s) adds `keyframes`: the times a lossless video cut
  can start at.

**Snap** returns `{path, t, mode, radius, rate, found, snapped, delta}`. `mode=zero` (default
radius 0.01 s, at most 0.5) finds the nearest sign change of the mono mix (of `chan`) and
returns the sample of the pair nearer zero (`value`; with more than one channel the mix
crosses zero where each channel need not, so a multichannel WAV/FLAC cut there can still click:
`mode=silence` is the safer snap for those); `mode=silence` (default radius 1 s, at most 10)
finds the nearest 20 ms window whose RMS is below `db` dBFS (default −45) and returns its
centre (`level_db`); with none, `found` is false and `snapped` is the quietest point.

### YouTube sources

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/youtube` | Add a video: `{"url": "<watch URL>"}` → yt-dlp fetches subtitles + metadata (no video download). Asynchronous: returns `{job_id, status}`; poll the job like a clip job (a yt-dlp failure shows up as the job's `error`). Already added: `{job_id: null, status: "done", entry}`. 400 = not a YouTube URL. |
| DELETE | `/api/youtube/{video_id}` | Remove an added video (metadata + transcript + any download). |
| POST | `/api/youtube/{video_id}/download` | Download the full video to the server (async — poll the returned `job_id` like a clip job; `job_id: null` = already downloaded). Once present, playback/keyframe/clipping all use the local file, and the stream-source restrictions below no longer apply. |
| DELETE | `/api/youtube/{video_id}/download` | Delete the local video file; the transcript and metadata stay. |

Added videos are addressed by the **virtual ref `yt:<video-id>`** everywhere a
`path` is accepted: `/api/items`, `/api/items/subtitles` (+`/reindex`, which
re-fetches the transcript), `/api/search`, `/api/bookmarks`,
`/api/media/keyframe` (echoes the requested time until downloaded), and `POST
/api/clip`. The pseudo-folder itself is `path=yt:` — browse it for the listing,
or pass it to `/api/search/folder` to dialogue-search every added video.
Preview streams via `/api/media/transcode?path=yt:<id>` (raw `/api/media` and
HLS don't apply); the web UI can alternatively embed the official YouTube
player, which is purely client-side — no API involved. Clips cut straight from
resolved stream URLs, so `split_channels` and `backend=mkvmerge` return 400 for
`yt:` refs. Requires `yt-dlp` on the backend PATH (reported by `/api/health`).

### Dialogue search
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/search?path=&query=&track=&limit=&min_score=&max_span=&machine=` | Rank dialogue matches in one file. |
| GET | `/api/search/folder?path=&query=&limit=&machine=` | Search dialogue across a folder (repeat `path=` for several; `yt:` and EPUB books count). |
| GET | `/api/search/folder/index-status?path=` | How much of a folder's subtitles are cached, for a folder of any size (a listing per folder and the cache's names: no extraction, no probe): `{total, indexed, no_subs, changed, changed_files, skipped, cap}`. `changed` counts files indexed before their subtitles changed (listed, up to 1000, in `changed_files`; see [below](#changed-subtitles)). `no_subs` counts files indexing found to have no subtitles at all (no sidecar, no text track); they are never offered for indexing. `cap` (500) is the most files `POST …/index` takes in one request; a bigger folder is indexed with `POST /api/search/library/index?path=`. `skipped` is always `false` now (kept for older clients). |
| POST | `/api/search/folder/index?path=&force=` | Pre-extract subtitles for a folder of at most `cap` files (streams progress; 400 over it). |
| GET | `/api/search/line-index` | The [line index](#the-line-index): `{entries, usable, backfill: {state, done, total, added, removed, started, finished, error}}`. `entries` counts the cached subtitle files a folder search can narrow down by word; `usable` is false when the index failed (searches then score every line). `backfill` is the run started with the server that fills it in from the cache: `state` is `idle`, `building`, `ready`, `stopped` or `failed`; `done` of `total` entries, `added` and `removed`, epoch-second `started`/`finished`. |
| POST | `/api/search/library/index?path=` | Start the **library index**: every media file under the library roots (or under `path`, a folder of any size) that isn't indexed yet, as a background job. Returns `{job_id, existing, paths}`; while one runs, this returns it with `existing: true` (one at a time). 400 when `path` isn't a folder. See below. |
| GET | `/api/search/library/index` | `{job, last}`: the running library index job (as `GET /api/jobs/{id}`, or null), and `last`: the last run's `result` (the current one's while it runs) plus `updated`, kept in the state dir across restarts; `status` is `scanning` or `indexing` while it runs, then `done`, `cancelled`, `failed`, or `interrupted` when a restart (or a server stop) cut it short; null before the first run. `failed` counts the files it failed on; `reasons` (the 10 most common) groups them as `[{reason, count}]`, and `errors` keeps the first 20 as `[{path, error}]`, for older clients. `failures` is the path of the full record, below. |
| GET | `/api/search/library/index/failures` | Every file the last (or running) library index run failed on, grouped by reason: `{started, paths, whole_library, failed, kept, cap, groups: [{reason, count, files: [{path, error}]}], updated}`, the most common reason first and each group's files by path. A `reason` is the error's first two lines with the file's own path and name as `<file>` and hex numbers (ffmpeg's pointers and byte offsets) as `0x…`, so one failure on many files is one group; each file's `error` is its whole message (its path as `<file>`), up to 500 characters. The record keeps up to `cap` (5000) files; past that a failure is only counted (`kept` < `failed`). Kept in the state dir across restarts, written with the run's summary (every 30 s while it runs); a run from before the record existed shows its 20-file sample. Before the first run, an empty record. |
| GET | `/api/index/changes` | Files whose subtitles changed since indexing, as the hourly check and the views found them. See [below](#changed-subtitles). |
| POST | `/api/index/changes/reindex` | Queue all of them for the re-index job. |
| POST | `/api/index/file` | Re-index files whose subtitles changed (the [re-index hooks](#re-index-hooks)): a JSON body `{"path": [...], "force": false}`, or `?path=&force=` (repeat `path=`). Queued; 202 (422 when no path could be queued, 400 for more than 1000 paths or a body that isn't JSON). |
| GET | `/api/index/file` | The re-index hooks' queue: `{job_id, job, pending, recent, token}`. |

`/api/search` returns `{query, count, matches: [{index, score, text, speaker,
start, end, start_ts, end_ts, cue_count, machine, source, track, sidecar, link}]}`. The `index` is what you pass back as
`match_index` when clipping. `/api/search/folder` returns `{query, folders,
files_scanned, not_indexed, changed, changed_files, books_not_searched, still_indexing, capped, count, truncated, matches: [{file, path, score,
text, speaker, start, end, start_ts, end_ts, cue_count, machine, source, track, sidecar, link}]}`: `limit` is the most matches
per file (default 5, at most 20); `count` is every match found, `matches` the best 500 of
them (`truncated` when there were more). `query` is at most 300 characters (422 beyond:
scoring grows with the square of the query's words, over every indexed line). Hidden folders
(`.snapshots`) are not searched, and a linked file counts once. It searches only **indexed** files, those whose subtitles
are cached (opened once, or indexed with `POST …/index`), however many there are, and
never extracts subtitles itself. `files_scanned` counts the files searched, `not_indexed` the media files
left out because they aren't indexed, and `books_not_searched` the read-along EPUB books
found in the folders (a book has no index; pass a book itself as `path` to search it).
`changed` counts the files left out because their subtitles changed since they were
indexed (up to 1000 listed in `changed_files`, for a re-index), and `not_indexed` only files
never indexed. `still_indexing` counts the indexed files left out because the server's line
index is being built and hasn't reached them (see [below](#the-line-index); 0 the rest of the
time, and nothing to index by hand: the same search is complete once it is built).
`capped: true` means any of these is above 0, so a line not found may be in a
file it didn't search. Its hits have no `index`: clip one with its
`path`, `start`, `end` and `text` as `cue_text`. `link` (here, on `/api/search/folder` hits, bookmarks and
clips-library entries) is a [deep link](#deep-links) to that line, present only when
`QC_PUBLIC_URL` is set. `machine: true` marks a hit on a [machine transcript](#machine-transcription)
line; at an equal score a subtitle line ranks first. `machine=exclude` searches the subtitles
alone, `machine=only` the machine lines alone.

#### Where a line came from

A hit on a library file, from either search, says which subtitles its line came from:

| `source` | Also | The line is from |
|---|---|---|
| `"embedded"` | `track`: the subtitle track (`s:N`, a number) | A subtitle track inside the file. |
| `"sidecar"` | `sidecar`: the subtitle file's name | A subtitle file next to it (`movie.en.srt`). |
| `"machine"` | | A machine transcript (`machine` is `true`). |

A field that doesn't apply is **left out**, not `null`: `track` is there only for an embedded
track. Pass it on as `track` to [`POST /api/jellyfin/play`](#now-playing-jellyfin) or
`POST /api/play/targets/{id}` to have that very track turned on. Hits in YouTube videos and
audiobooks have none of the three.

A file indexed by an older version has no record of which subtitles were chosen. The server
then works it out from what it has cached, without reading the media: a sidecar next to the
file now is the one, else the track whose own cached copy holds the same lines. When neither
settles it (no such copy, or two tracks with the same lines), its hits have none of the three
until the file is indexed again (`POST /api/items/subtitles/reindex`, or `index.build --force`
for a folder). Nothing is re-indexed for this by itself. What it works out is kept in the state
dir (`sub_sources.json`; deleting it only means working it out again).

#### The line index

A folder or whole-library search scores only the lines that could reach `min_score`. The
**line index** (`line_index.sqlite` in the state dir) records where each word is in each
cached subtitle file: which cues, and where in the cue. A search looks up the query's
words, and the words within a typo of them, and scores only the windows of cues that hold
enough of them close enough together. A window whose words are too few, or too far
apart, can't reach `min_score`, so the results are the same lines, in the same order and
with the same `count`, as scoring every line. A misheard or missing word still matches:
what counts is the share of the query's words found, not all of them. A search over
2000 or more indexed files runs in up to 4 worker processes. The index is kept current as
files are indexed, re-indexed or cleared. When the server starts, it fills itself in from
the subtitles already cached: no extraction, no media read, and it resumes after a
restart. An index written by an older version is rebuilt the same way. Files with machine
transcript lines, and queries in a script written without spaces (Japanese, Chinese, Thai),
are scored line by line. See `GET /api/search/line-index` and the CLI's `index.lines`.

While it is being built (`backfill.state` is `building`: minutes, the first time on a big
library), a search with at most 200 files the index can't narrow down scores those line by
line, and its answer is complete. With more, it leaves them out and answers at once from
the files the index has: `still_indexing` counts the ones left out, `files_scanned` doesn't
include them, and `capped` is true. A query in a script written without spaces then leaves
out every file without machine transcript lines. Searches that do score line by line take
turns meanwhile, one at a time.

The rest of the time such a search scores every file, however many. One with more than 200
files to score line by line (the index failed: `usable` is false; a query in a script
written without spaces; that many machine transcripts, books and YouTube items) can take
minutes on a big library, so these take turns: one runs and up to three wait. One more is
refused at once with **503** and `Retry-After: 30`; ask again later, or search a smaller
folder. Searches the index narrows down never wait for them.

A search still running when the server is told to stop ends with **503** and `Retry-After`.

For a folder set of 2000 or more media files (a whole library), the folder listing and
each file's subtitle-source mtime are kept between searches and refreshed in the
background when they are older than a minute. A file indexed or re-indexed through
QuipClipper is searched at once. A change made outside it (a new file, a deleted one, a
subtitle replaced with no [re-index hook](#re-index-hooks)) shows up in a search once a
refresh has run, about a minute after the change at most for a library searched
regularly. Until then a deleted file's lines can still come up, and a replaced subtitle's
old lines are searched instead of being left out as `changed`. Smaller folder sets are
listed afresh on every search. The server lists the whole library (every media root) in
the background when it starts, so the first whole-library search after a restart finds
the listing ready.

How fast: on a home library (~32k media files, ~24k with subtitles indexed, on a busy
6-core host), a warm whole-library search for a distinctive line ("you're gonna need a
bigger boat", "houston we have a problem") took 2.5-3.5 s instead of minutes. A line
of common words ("may the force be with you", "i am your father") took 8-20 s: thousands
of windows hold enough of its words to have to be scored. The first search after a start
lists the folders and takes ~20 s.

### Machine transcription

whisper.cpp hears what the subtitles leave out (M21). It only runs when asked: nothing
transcribes on its own. Each run is a job in its own one-at-a-time pool, at idle CPU and
I/O priority with at most 3 threads, and stores its lines in the state dir, never next to
the media. On where `whisper-cli` and a model are installed (`QC_WHISPER_MODEL`, the
NixOS module's `transcribe.*`), unless `QC_TRANSCRIBE=0`. Off, every endpoint here answers
**404** with the reason; forced on (`QC_TRANSCRIBE=1`) without whisper or a model, the ones
that run whisper answer 503 and `/api/health`'s `transcribe.available` is false.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/items/transcribe` | Start transcribing (job): `{path, mode, start, end, model, audio, redo}`. `mode` is `range` (`start`..`end`, seconds), `gaps` (every stretch of 4 s or more between subtitle lines) or `file`; omitted, it is `range` when `start` is given, else `gaps`. `model` names one the server has (`/api/health`'s `transcribe.models`: `small.en`, the default, and `medium.en` when installed); never a path. Parts done before are skipped unless `redo`. Returns `{job_id}` (`existing: true` when the same request is already queued or running). The job's `progress` reads `"1:10 of 4:00 transcribed"`, with `progress_done`/`progress_total`/`progress_left` in seconds ([jobs](#clipping--jobs)); `DELETE /api/jobs/{id}` stops it, keeping finished chunks (3 minutes each). A server restart doesn't end the request: it is [queued again](#after-a-restart) and carries on from there. Its `result`: `{path, mode, model, transcribed: [[start, end]…], new_lines, transcript, note?}`. 422: a bad range (end before start, or past a week), a model the server lacks, or a YouTube/EPUB ref; 404: not a file; 503: transcription isn't set up. |
| GET | `/api/items/transcript?path=&fmt=&lines=&source=` | A file's machine transcript (json): `{path, stored, library, writable, sidecar_name, lines: [{start, end, text, source}]}`. `stored` is `{ranges, covered, lines, models, language, updated, engine}` or null; `library` names the copies next to the file. `fmt=srt` or `vtt` downloads the lines. By default `lines` holds the stored transcript and the library copies together; `lines=machine` gives only the stored lines no subtitle has (what Copy to library writes), `lines=all` the whole stored transcript, and then a `fmt=srt`/`vtt` with nothing to serve is a 404 (no transcript, or the subtitles have every line). `source=jellyfin`: `path` is as Jellyfin reports it, mapped as for [`POST /api/index/file`](#re-index-hooks) (503 while the map isn't derived yet). The Jellyfin plugin's subtitle provider reads these with its `transcripts.read` token. |
| DELETE | `/api/items/transcript?path=` | Delete the stored transcript → `{deleted}` (a library copy stays). |
| POST | `/api/items/transcript/library?path=` | Copy the machine lines (those no subtitle line has) next to the file as `<name>.<lang>.whisper.srt` → `{sidecar, lines}`. QuipClipper reads that file as machine lines, never as the file's subtitles; the captions then show them, and Jellyfin offers it as a subtitle track. 403 = a read-only folder (needs `writableMediaRoots`), 404 = no transcript, 409 = no line left that the subtitles don't already have. |
| DELETE | `/api/items/transcript/library?path=` | Remove this file's copies next to it (`<name>.<lang>.whisper.srt`/`.vtt`; never another file's, such as `<name>.Part2.en.whisper.srt`) → `{removed}`. 403 = a read-only folder. |
| POST | `/api/search/folder/transcribe` | Transcribe a folder's files one after another (job): `{path, mode, model}`. `mode=nosubs` (default) does whole files that have no subtitles, audio files with no transcript included; `gaps` does the gaps in every subtitled file. Files already done are skipped, and so is a file whose subtitles can't be checked (an `error` in its `files` entry: a whole-file run of a subtitled film would cost hours). In `gaps` mode, a file not indexed yet has its subtitles extracted first, at idle priority as the folder index does (Cancel stops that too). Returns `{job_id, candidates}`, or `{job_id: null, candidates: 0}` when there is nothing to do. Progress reads `"3/41 files, <name>: 1:10 of 4:00 transcribed"`; the `result` is `{path, mode, model, files: [{name, path, new_lines, error?}], new_lines, note}`. 400 = over 500 files (audio counted too) or not a folder; 422 = a model the server lacks. A server restart [queues it again](#after-a-restart). |
| GET | `/api/transcripts/orphans?stale=` | The stored transcripts a clean would delete, deleting nothing → `{count, orphans: [{file, path, reason}]}` (at most 200 listed). `reason` is `gone` (the media file was deleted), `stale` (only with `stale=true`: the media file was replaced since), `unreadable` (an older store format or a broken file) or `partial` (an interrupted save's temp file, over an hour old). A media file counts as gone only under a library root that is there and not empty, so a disk that isn't mounted loses nothing; a transcript of a file outside every root is left alone. |
| POST | `/api/transcripts/clean?stale=` | Delete what the GET lists → `{count, removed}`. Only ever on request: nothing sweeps the store on a timer or a scan. Copies in the library are never touched. |

#### After a restart

Every `POST /api/items/transcribe` and `POST /api/search/folder/transcribe` is on record in
the state dir (`transcribe-requests.json`) until its job is done, fails, or someone cancels
it. A server that starts queues again what it finds there, in the same order: a new job with
a new id, whose `label` ends in "carried on after a restart" and which `transcript.job` names
for the item. Finished chunks aren't heard again, not even a `redo`'s. The old job's id
answers 404. A request whose file is gone, whose model the server no longer has, or during
which the server died three times in a row without finishing a chunk is dropped, with a line
in the server's log. While transcription is off or not set up, or a media root isn't
mounted, the requests under it wait for a later start.

A job can read `failed`, "cut short from outside", when a service manager stopped whisper
along with the server. It stays on record too; dismissing it (`DELETE /api/jobs/{id}`)
forgets it.

#### Transcribing audio an app sends

`POST /api/transcribe` hears one audio file the caller sends, such as a LeadStinger sample
with no subtitles, and gives back its lines with **word timings**. Nothing is kept: no
stored transcript, nothing in the media or clips folders.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/transcribe?lang=&model=` | Start transcribing the request body (job). The body is the audio file itself, any `Content-Type` (`audio/wav`, `application/octet-stream`…; no multipart, no JSON): anything ffmpeg decodes. Its first audio stream is mixed to mono 16 kHz. `model` is one the server has (`transcribe.models`; default `default_model`); `lang` a language code (default the server's, `en`; an English-only `*.en` model hears `en` only). Returns `{job_id, duration}`, `duration` being the audio's length in seconds. |

Follow the job with `GET /api/jobs/{id}` (`progress` reads `"0:12 of 0:40 transcribed"`) and
stop it with `DELETE /api/jobs/{id}` (`{cancelled}` while it waits, `{cancelling}` while it
runs; it then ends `cancelled` with no `result`). A finished job's `result`:

```json
{
  "cues": [
    {"start": 0.5, "end": 1.5, "text": "Hailing frequencies open.", "machine": true,
     "words": [{"start": 0.5, "end": 0.9, "text": "Hailing"},
               {"start": 0.9, "end": 1.3, "text": "frequencies"},
               {"start": 1.3, "end": 1.5, "text": "open."}]}
  ],
  "cues_source": {"kind": "machine", "engine": "whisper.cpp", "model": "small.en", "lang": "en"},
  "duration": 3.0
}
```

The cues are [subtitle cues](#subtitle-cues) with `words` filled in: seconds inside the sent
file, rounded to the millisecond, clamped to `[0, duration]`, in order. `text` is the line
with sound descriptions (`[Music]`) and whisper's stock outro lines left out, as for every
machine line; a file with no speech gives `"cues": []`. Each word starts as whisper.cpp's own
timing (its `-ojf` tokens joined into words: a word keeps the punctuation after it), from
its first token's start to its last token's end, and is then moved onto the pauses in the
audio. whisper gets a word right after another word, but after a pause it puts the word at
the end of the one before (on film dialogue a line's first words can land a second early,
in the silence before it). So each clear pause in the decoded audio (at least 0.2 s, near
silence or 25 dB under the speech around it) is matched to the gap between two words that
whisper puts nearest it, preferring a new line or punctuation: the word after it starts
where the sound starts again, the word before it ends where the sound stopped, and the
words between two pauses keep whisper's proportions. A start never moves more than 0.15 s
earlier than whisper's, a word never grows by more than 0.6 s, and over music or steady
noise, with no clear pause, nothing moves. Measured with small.en on six film and TV clips
against the speech in their centre channel: on the three whose audio has clear pauses, the
word starts nearest each place speech resumes went from 0.14-0.33 s off on average to
0.05-0.12 s (a line's first word, hand-checked: from up to 1.1 s early to within 0.06 s), and
ends from 0.2-0.86 s to 0.03-0.76 s; the other three (noise, a ship's hum) were left as they
were. Words stay in order and never overlap, and a cue spans its
first word to its last. `cues_source.lang` is the language asked for (whisper's own guess with
`lang=auto` on a multilingual model).

The job waits in the same one-at-a-time pool as every other transcription, at idle priority
with the same thread cap, so an upload never slows playback or the library index; it may
queue behind a long run. Decoding the upload (a second or two of ffmpeg, idle priority)
happens before the reply.

**Limits.** Read as it arrives, with a hard cap whatever `Content-Length` says:

| Answer | When |
|---|---|
| `413` | Over `QC_TRANSCRIBE_UPLOAD_MAX_MB` (default 64 MiB; a `Content-Length` over it is refused before reading), or audio longer than `QC_TRANSCRIBE_UPLOAD_MAX_SECONDS` (default 300 s). |
| `400` | An empty body, or nothing ffmpeg can decode as audio. |
| `422` | A model the server lacks, a language that isn't a code, or a non-English `lang` with an English-only model. |
| `429` | 4 uploads are already waiting or being heard; try again when one is done. |
| `503` | Transcription is off here (`QC_TRANSCRIBE=0`, or no whisper.cpp), whisper.cpp or its model is missing, or uploads are off (either cap set to `0`). Unlike the endpoints above, off is `503`, not `404`. |

An upload's audio waits in the state dir (`transcribe-uploads/`, one folder per upload, only
the service can read it) and is deleted when its job ends, fails or is cancelled, also when
it was cancelled before it started; a folder left by a crash is deleted when the server
starts, so a restart ends these jobs for good: send the audio again. The bundled nginx passes the body through as it arrives (`proxy_request_buffering
off`) rather than spooling it.

**Who may call it:** any API token (`QC_API_TOKEN`), a paired app's full-access token, or a
browser (with the CSRF header). A paired app that asks for [scopes](#scopes) needs
`transcribe`; such a token can then follow and cancel only the jobs it started (any other job
id is `404`, `GET /api/jobs` is `403`).

Where `/api/health` and `/api/config` have a `transcribe` block, it says whether uploads are
taken: `upload` is `{max_bytes, max_seconds}`, or `false` (uploads off, or transcription not
set up). With transcription off there is no `transcribe` block at all, so an app offers this
only where `transcribe.upload` is an object.

The CLI's `transcribe.file FILE [--lang] [--model]` sends a file and waits; without a
server it hears the file on this machine.

`/api/items` adds `transcript: {stored, library, writable, sidecar_name[, job]}` for a library
file, `job` being the id of the queued or running `POST /api/items/transcribe` job for that
file, whoever started it (also in `GET /api/items/transcript`). `/api/library/browse` lists an audio file with a machine transcript (stored or in the
library) like one with a transcript beside it, and marks entries `has_transcript` (not for a
transcript of the file a replaced one used to be).
`/api/search/folder/index-status` adds `transcribed` (files with a machine transcript) and
`audio_untranscribed` (audio files with no transcript of any kind, outside `total`).

While it's on, the rest of the API changes too:

- `/api/health` gains `tools["whisper-cli"]` and `transcribe`: `{enabled, available, engine,
  binary, models: [{name, size, present}], default_model, threads, max_threads, vad,
  language, upload}`; `/api/config` gains `transcribe` (`{available, models, default_model,
  threads, language, upload}`). `upload` is `{max_bytes, max_seconds}` or `false`
  ([above](#transcribing-audio-an-app-sends)). Off, neither appears.
- `/api/items/subtitles` (`fmt=json`) cues carry `source`: `"machine"` for a machine line,
  else null. `machine=include` (the default) mixes them in, `exclude` leaves them out, `only`
  gives them alone. The captions carry only machine lines copied into the library, as
  `<c.machine>≈ …</c>`.
- `/api/search` and `/api/search/folder` take the same `machine=` and mark a hit on a machine
  line `machine: true`; at an equal score a subtitle line ranks first. A folder search also
  searches a file that isn't indexed on its stored machine transcript.
- Off, machine lines are left out everywhere and `machine=only` answers 404.

The guide, with the settings and the web app: [TRANSCRIPTION.md](TRANSCRIPTION.md).

### Re-index hooks

How Bazarr, Sonarr and Radarr (or anything) tell QuipClipper that a file's subtitles
changed, so it re-indexes that file instead of leaving it out of search. Setup, the hook
script and the troubleshooting table: [HOOKS.md](HOOKS.md).

`POST /api/index/file` takes the files (at most 1000) in a JSON body,
`{"path": [...], "force": false}` (`paths` works too; the CLI and the hook script send this),
as `path=` query parameters (repeat it; a proxy refuses a query over ~8 KB with HTTP 414, so
long lists belong in the body), or a Sonarr or Radarr webhook body as it
comes (the paths in `episodeFile`, `episodeFiles`, `movieFile`, `renamedEpisodeFiles` and
`renamedMovieFiles`; a `Test` event answers 200 with `queued: 0`). Each path is a media file
or a subtitle file (its media file is the one in the same folder whose name, up to its
extension, starts the subtitle's name; the longest such name wins), in the caller's own
paths: `QC_PATH_MAP` maps them onto this server's (longest prefix first) before they are
checked against the media roots. It is JSON, an object or a list of pairs
(`{"/tv": "/media/shows", "/movies": "/media/movies"}`; any path, which is what the NixOS
module writes), or plain `<theirs>=<ours>` pairs with `:` or `;` between them
(`/tv=/media/shows:/movies=/media/movies`), where a backslash makes the next character
literal (`/tv\:x=/media/shows` for a path holding `:`; also `\;`, `\=`, `\\`). A value
starting with `{` or `[` that isn't valid JSON maps nothing (and is logged).
`QC_JELLYFIN_PATH_MAP` reads the same way. It returns at once with `{job_id, queued, files: [{path, media, status}], event}` (`queued` counts media files, so an
episode and its subtitle count once), a
`status` per path: `queued`, `already_queued` (waiting already: Bazarr calls once per
subtitle), `outside_roots` (with the `mapped` path), `not_found`, `no_media` (a subtitle with
no media file beside it), `not_media` or `invalid`. 202 when any path was queued, 422 (same
body plus `detail`) when none was, 400 with no path at all.

The queued files are re-indexed by one job (label "Re-index changed subtitles (low
priority)") in the library index's single-worker pool, so it never runs beside a library run;
a running library run takes the queued files between its own instead. Each file is read at
idle priority, like the library index, and only if its index entry is out of date
(`force=true` re-reads it anyway). `GET /api/index/file` lists the files `pending` and the
last 50 `recent` results, each `{path, status, at, error?}` with `status` `indexed`,
`current`, `no_subs`, `missing`, `failed` or `cancelled`, and `token`: whether this request's
token was accepted (false when the server has no token set, so a hook's POST would meet the
CSRF guard). Cancelling the job (`DELETE /api/jobs/{id}`) drops the files still waiting; one
cancelled before it started leaves them for the next request's job. While a library run is going,
it takes the queued files between its own, and once it has emptied the queue it cancels the
re-index job waiting behind it; if the run is cancelled while it re-indexes a hook's file,
that file goes back to the front of the queue. A path already under a media root is used as
it is; only other paths go through `QC_PATH_MAP`.

**`"source": "jellyfin"`** (in the body, or `source=jellyfin` in the query) says the paths
are Jellyfin's, as the [Jellyfin plugin](HOOKS.md#4-jellyfin-the-plugin) sends them: they
go through Jellyfin's path map (`QC_JELLYFIN_PATH_MAP`, or the one [derived](#titles-and-artwork-jellyfin)
when that is unset) instead of `QC_PATH_MAP`. Any other `source` is a `400`. While no map has
been derived yet (a fresh server, `QC_JELLYFIN_PATH_MAP` unset) it answers `503`, so the plugin
tries again instead of dropping the paths.

<a id="changed-subtitles"></a>**Changed subtitles.** A file's index entry belongs to one version
of its subtitle source (its sidecar's date, or the file's own for embedded subtitles), so
`index_state` (library rows) is `changed` for a file that was indexed but whose subtitles
changed since, as opposed to `not_indexed` for one never indexed. Index-status and folder
search count and list such files, and remember them; so does a background pass over the
library roots every `QC_INDEX_CHECK_INTERVAL` seconds (3600, the first two minutes after a
start; `0` = off), which lists folders and reads file dates only, at the idle I/O class (its
CPU priority stays normal: the thread holds the interpreter lock, and parked at idle CPU it
would stall every request), never extracting or reading a subtitle file. It is skipped while
the previous one still runs and while a library run or a re-index job is going, and a media
root that is missing or empty (an unmounted pool) keeps the last result and reports the
error. `GET /api/index/changes` returns
`{changed, files, last_check: {at, files, changed, duration_s, error?}, interval_s,
checking}` (up to 1000 `files`), and `POST /api/index/changes/reindex` queues every one of
them for the re-index job and returns at once (as `POST /api/index/file` answers; 200 with
`queued: 0` when there are none). These are the server's own paths, so it checks only that
each is under a media root by name (`outside_roots` otherwise, and dropped from the list);
a file gone since the check is the job's to find, as `missing`. Nothing is ever re-indexed
by the checks themselves. A file leaves the list when its subtitles are read again (that
job, a library run, a folder's `POST /api/search/folder/index`,
`POST /api/items/subtitles/reindex`, or opening or searching the file on its own) or when a
check sees it current.

The hooks call `/api/index/file` with an API token, or with a **hook token**
(`QC_HOOK_TOKEN`, comma-separated to rotate, or a file named by `QC_HOOK_TOKEN_FILE`) sent the
same ways (`X-API-Key`, `Bearer`, or `-u hook:<token>`). A hook token opens `GET` and
`POST /api/index/file` and nothing else: anywhere else it gets 403. Behind a password gate,
the Docker image's nginx accepts the `hook` login when `QC_HOOK_TOKEN` is set on the `web`
service. A Basic login named `hook` is refused (403) on every other route whatever its
password, so a token the server doesn't know (unset, or rotated on one side only) never passes
as a person. With only hook tokens set (no `QC_API_TOKEN`), an unknown `Bearer`/`X-API-Key`
gets 401 on `/api/index/file` only, and is ignored elsewhere. Without a token (the web app's **Re-index them**), a POST needs the CSRF header like
any other.

`score` (0 to 100, one decimal) is 100 only when the line holds the query's words verbatim:
in order and contiguous, after case, punctuation, apostrophes and subtitle markup are
normalised away. The words in order with a typo, a word missing or an extra word score up to
99, and the words in any order at most 75, less the more other words lie between them
(D-041). A word the query gives twice needs to be in the line twice. Text beyond ASCII is
NFKC-normalised, and combining marks (accents, Indic vowel signs) belong to their word.
Matches come best first; at an equal score
the line closest to the whole query comes first, then (folder search) by path and time, so
equal hits keep one order. `min_score` (default 60)
drops matches below it; `min_score=100` keeps only verbatim lines.

### Media (preview/streaming)
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/media?path=` | Stream the raw file. |
| GET | `/api/media/keyframe?path=&time=` | Nearest keyframe at/just before `time`. |
| GET | `/api/media/transcode?path=&...` | On-the-fly transcode stream (desktop preview). |
| GET | `/api/media/hls?path=[&start=][&venc=][&audio=][&chan=]` | The player's HLS playlist (iOS, and desktop via hls.js, when the browser can't play the file as it is): a VOD playlist of the whole file, its `EXT-X-START` at `start` (s; with the video copied, the keyframe at or before it). Its fMP4 segments, `/api/media/hls/{token}/init.mp4` and `…/{token}/NNNNN.m4s`, are cut when first asked for, so playback starts at once wherever `start` is (D-149), and kept on disk within `QC_HLS_CACHE_MB` (one removed since is cut again); 502 with ffmpeg's reason when a cut fails. Video copied (`venc=1`: H.264), audio AAC (`audio` a:N, `chan` a channel subset). Clients just follow the playlist. |
| GET | `/api/media/audio?path=&start=&end=[&audio=]` | A small audio-only excerpt of `start..end` (at most 120 s): mono AAC at 64 kb/s as an ADTS stream (`audio/aac`), video dropped, `audio` the stream (a:N, default the first). What the search results' Listen button plays in place (`item.listen` saves it; the `Content-Disposition` names the file `<stem>_<start>-<end>.aac`). Streamed as ffmpeg makes it, not cached; 400 for an empty or overlong range. |

### Signed media links

A player that can't send a token (VLC) gets a short-lived link that carries its own proof
(M27, D-133). A paired app with the `media.link` scope (or a full token, or `QC_API_TOKEN`)
asks; CLI `media.link`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/media/link?path=[&subtitles=eng][&track=][&subtitles_format=srt\|vtt][&start=]` | `{"url", "subtitles_url", "expires_at", "starts_at"}` for a file under the media roots. |
| GET, HEAD | `/api/media/s/{token}/{name}` | What a link opens: the raw file with Range requests (`206`), its subtitles as SRT (`application/x-subrip`) or WebVTT, or (a link with `start`) an HLS playlist and its segments. No token, no password. |

```json
{"url": "https://quip.example/api/media/s/eyJ2Ijox….Xb3k…/Film%20(2001).mkv",
 "subtitles_url": "https://quip.example/api/media/s/eyJ2Ijox….q9Lw…/Film%20(2001).eng.srt",
 "expires_at": "2026-11-20T14:00:00Z",
 "starts_at": null}
```

- **What it links:** `url` the file itself. `subtitles_url` the subtitle track `track` (the
  one a line was found in, as search results name it) when given; else, with `subtitles`
  (any [code of the language](#language-codes)), the first non-forced text subtitles in that
  language, a sidecar before an embedded track and full dialogue before SDH; `null` when
  neither is asked for or there are none. `subtitles_format` is `srt` (default) or `vtt`.
  The last path segment is the file's name for the player to show; it changes nothing.
  VLC for Android (TV included, tried with 3.7.2) takes subtitles only as a local file
  path (its `subtitles_location` extra is read as a path, never a link), so an app
  downloads `subtitles_url` to shared storage and passes that path; players that open a
  subtitle link load `subtitles_url` directly.
- **Starting at a line** (`start`, seconds; D-137), for a player that takes no start time
  (VLC for iOS): `url` is then `…/<stem>.m3u8`, an HLS VOD playlist (`EXT-X-ENDLIST`) of
  the **whole** file whose `EXT-X-START` is `start`, and `starts_at` is where playback
  really begins: the keyframe at or before `start` (`304.0` for `start=305` in a film with
  a keyframe every 4 s). The lead-in is the caller's: ask for a few seconds before the
  line. Segments are `…/NNNNN.ts` beside the playlist (same token), 10 s of the file's
  timeline each, cut on demand by ffmpeg stream copy into MPEG-TS (no re-encoding,
  nothing written to disk; a cut stops when its request ends or the server stops). The
  segments keep the file's own timestamps, so `subtitles_url` is the same as without
  `start` and stays in sync. In VLC (tried with desktop VLC 3.0.24, the libvlc branch VLC
  for iOS uses) the viewer sees the film's full length, can seek back before the line to
  the beginning and forward to the end, and pause; a seek lands within a keyframe
  interval of where it was aimed. A player that ignores `EXT-X-START` starts at the
  beginning. Only what MPEG-TS carries is streamed: video other than H.264, HEVC, MPEG-1/2,
  MPEG-4 Part 2 or VC-1 (AV1, VP9…) is refused with `422`, and audio tracks other than
  AAC, AC-3, E-AC-3, MP2, MP3, DTS, TrueHD or Opus (FLAC, PCM, Vorbis…) are left out
  (`422` when none is left and there is no video); the default audio track comes first.
  Embedded subtitles aren't in the stream (use `subtitles_url`). `start` at or past the
  end is `400`. Without `start`, `starts_at` is `null`. CLI `media.link --start 305`.
- **Kinds:** the signed payload names what it opens (`k`: `file`, `subs`, or `hls` for a
  start link, which also signs the start, the file's length and the streams to copy), so
  a later variant is another kind behind the same signing and route.
- **Where it points:** `QC_PUBLIC_URL`, else the address the request reached the server at,
  else the advertised one; a link relative to the server when none is known.
- **How long:** 6 hours from issue (`expires_at`), enough to watch a film through.
- **Refused at issue:** a path outside the media roots (`403`), a folder or missing file
  (`404`), YouTube items and audiobook chapters (`400`), a token without the scope (`403`).
- **What a link proves:** the token is `<payload>.<signature>`: base64url JSON naming the
  resolved path, the kind (file, subtitles and which, or a start link and where), the expiry and the
  issuing client, and an HMAC-SHA256 of it under a key kept in `state_dir/media-link.key`
  (0600, made on first use). The server checks, on every request: the signature (constant
  time), the expiry, that the issuing client is still paired with `media.link` or full access
  (disconnecting or revoking the app kills its links), and that the path still resolves to
  the same file inside the media roots. A bad, expired, revoked or unknown link answers
  `404 {"detail": "Not Found"}`, exactly what an unknown route answers. Deleting
  `media-link.key` kills every link at once (links a person made with `QC_API_TOKEN` have
  no client to revoke).
- **Kept out of logs:** the backend rewrites the token in uvicorn's access log to
  `<redacted>`; the bundled nginx doesn't log the route. Anyone holding a link can play
  that one file until it expires, so treat it like a password; it names the file's path.
- **Behind the password gate** the link route passes without the password (GET/HEAD only,
  its raw URI checked); see [DEPLOY.md](DEPLOY.md#signed-media-links-behind-the-password-gate).
  `QC_PROXY_SECRET` still applies.

### Clipping & jobs
| Method | Path | Purpose |
|---|---|---|
| POST | `/api/clip` | Start a clip job (JSON body, see below). Returns `{job_id, status}`. |
| POST | `/api/clip/still` | Save one frame of a video as a picture (JSON body, [below](#post-apiclipstill-body)). Returns `{job_id, status}`. |
| GET | `/api/clip/estimate?path=` | About how large a re-encoded video clip will be, before cutting it ([below](#get-apiclipestimate)). |
| GET | `/api/jobs?active=` | `{jobs}`: every queued or running job, newest first, however many and however old, then the 20 that ended last. `active=true`: only the queued and running ones, so `{"jobs": []}` means nothing is in progress (a restart would end anything listed; [transcriptions](#after-a-restart) start again). |
| GET | `/api/jobs/{id}` | One job's status/result: `files` it wrote (`{name, size, clip}`, where `clip` is the file's path in the clips library, as `/api/clips/download/{clip}` takes it) and, for some jobs, a `result` object (the link of a Send to LeadStinger job). |
| DELETE | `/api/jobs/{id}` | Cancel a queued job / prune a finished one → `{cancelled}`; a running job that can stop (folder subtitle backfill, a LeadStinger set, the clips backfill) → `{cancelling}`; any other running job (a clip cut) → 409, and it finishes. |
| GET | `/api/jobs/{id}/download/{filename}` | Download a finished clip by name. |

A job is `{id, status, label, created[, progress, progress_done, progress_total, progress_left, progress_files, started, finished, elapsed, files, result, error]}`
where `status` is `queued|running|done|failed|cancelled`; `progress` is a line of words, and a
transcription also says it in numbers: `progress_done` of `progress_total` seconds heard,
`progress_left` its estimate of the seconds to go (only while running, once it has run long
enough to judge its pace), and for a folder transcription `progress_files: [i, n]`, the
file it is on (the seconds are then that file's). Jobs live in the server's memory: a restart
ends them, and `GET /api/jobs/{id}` then answers 404 (a transcription of a library file or
folder is [queued again](#after-a-restart) as a new job). `files` is
`[{name, size, clip}]` once done, `result` is what some jobs hand back (above), and
`error` is the failure message on a failed job.

### Clips library
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/clips?folder=&recursive=&q=&kind=&since=&sort=` | List the clips library: a folder's subfolders, clips and set files, or everything under it, each with its metadata. Each clip has a `link` that opens it in the workspace (with `QC_PUBLIC_URL`). The fields are a versioned contract: [Clips library contract](#clips-library-contract). |
| GET | `/api/clips/download/{path}?as=flac` | Download a clip or set file; `as=flac` converts a clip to a full-mix FLAC first. |
| GET | `/api/clips/stream/{path}` | Stream a finished clip (HTTP Range works, for previews). |
| POST | `/api/clips/backfill` | Give clips cut before sidecars existed their metadata (job). |

### LeadStinger set files
| Method | Path | Purpose |
|---|---|---|
| POST | `/api/leadstinger/set` | Cut lines as FLAC with their padding and zip them as a [LeadStinger](https://github.com/weckere/leadstinger) set file (job). |

The body is `{name?, hosted?, items: [{path, start?, end?, title?, notes?, track?, before?, after?}]}`
(1–200 items). Each item is a search hit, a bookmark or a clips-library file (no `start`:
the whole file, no padding). `before`/`after` are the clip's padding as for `/api/clip`
(0–60 s, default 0). The job cuts `[start − before, end + after]` as a full-mix FLAC
(every channel kept) and writes `LeadStinger/<name>.lsset` in the clips library:
`manifest.json` (LeadStinger's starter-pack format) plus one folder for the set. Each
tile's `trim_start`/`trim_end` sit on the line, so the padding is handle audio and the cut
points can still be moved in LeadStinger. A tile whose source has subtitles also carries
`cues`: the subtitle lines inside its file, in the tile file's own seconds, exactly as the
sidecar's [`cues`](#subtitle-cues) (an item's `track` picks the subtitles; a clips-library
file brings the cues of its own sidecar). A tile without subtitles has no `cues`; a reader
that doesn't know the field ignores it. Without `name`, the set is named after the
movie or show when every clip comes from it, else `quipclipper <date>`; LeadStinger
numbers a name that's already taken. Download it with
`GET /api/jobs/{id}/download/<name>.lsset`; import it with LeadStinger's File ▸ Import
Set…, a drop on its window, or `leadstinger-cli set.import`.

When the server can name its address (as for [the links](#send-to-leadstinger-links)
below), the finished job also carries `result: {link, clip}`: the set's
`leadstinger://quip` link, whose `clip` is the set file in the clips library and which
has no `title`, `start`, `end` or `set`. Opening it makes LeadStinger download the set
file and import it as a set of tiles; a LeadStinger that doesn't take a set by link yet
needs the download. Without an address the job is the same, with no `result`.
`"hosted": true` also keeps the set on the server as a [hosted set](#hosted-sets), and adds
its summary to the result as `set`.

```json
{"id": "…", "status": "done", "files": [{"name": "Borg.lsset", "size": 1234567}],
 "result": {"link": "leadstinger://quip?server=https%3A%2F%2Fquip.example&clip=LeadStinger%2FBorg.lsset",
            "clip": "LeadStinger/Borg.lsset"}}
```

### Send to LeadStinger (links)
| Method | Path | Purpose |
|---|---|---|
| POST | `/api/leadstinger/quip` | Cut one line as FLAC with its padding into the clips library and make its `leadstinger://quip` link (job). |
| GET | `/api/leadstinger/link?clip=&title=&start=&end=&set=` | The `leadstinger://quip` link for a clip already in the clips library. |

The link's `server` is `QC_PUBLIC_URL` (this server's base URL as LeadStinger reaches it);
without it, the URL the [LAN advertiser](#lan-advertising) announces (`state_dir/advertise.json`);
without that, the base URL the request reached the app at: `X-Forwarded-Proto`,
`X-Forwarded-Host` and `X-Forwarded-Prefix` from a proxy in front when present, else
`X-Quip-Host` (the `Host` the browser sent, port included, as the bundled nginx passes it
on), else the `Host` header, and the connection's scheme. The bundled nginx (Docker and
NixOS) leaves the `X-Forwarded-*` headers to a proxy in front of it, so the web UI's links
name the address the browser is using. When none of these
gives a usable URL, both answer 503. `/api/config`'s `link_server` says which URL that is
for the asking browser. The link names this server and a clip path, never a token:
LeadStinger downloads `GET /api/clips/download/{clip}` itself with the token it got by
[pairing](#pairing) or was connected with (`leadstinger-cli quip.connect <url> --token -`),
and asks before it trusts a server it doesn't know yet. [Deep links](#deep-links) still need
`QC_PUBLIC_URL`. The format is LeadStinger's own
(decision D-076 there, its `docs/QUIPCLIPPER.md`):

```text
leadstinger://quip?server=<QC_PUBLIC_URL>&clip=<clip path>&title=<text>&start=<s>&end=<s>&set=<name>
```

Every value is percent-encoded as `encodeURIComponent` does (a `+` goes out as `%2B`);
`title`, `start`, `end` and `set` are left out when empty. `title` is cut to one line of
200 characters and `set` to 100. `start`/`end` are plain decimals (at most 3 places).

`POST /api/leadstinger/quip` takes `{path, start, end, title?, before?, after?, set?, track?}`:
the line's span in the source, the tile's title (usually the line), the padding kept either
side as handle audio around the tile's trim (`before`/`after`, default 2 s each, at most
60; 0 = none), the LeadStinger set to put the tile in (made there if missing; default
its current set) and the subtitle track (`s:N`) whose lines go into the clip's sidecar as
[`cues`](#subtitle-cues) (default: the best one, as search picks it). The job cuts `[start − before, end + after]`, clamped to the file (a
line near either end gets a shorter handle), as a full-mix FLAC
into `LeadStinger/` in the clips library. The finished job carries
`result: {link, clip, start, end}`, where `start`/`end` are the line *inside* the clip:

```json
{"id": "…", "status": "done", "files": [{"name": "S03E26_00-33-20_Resistance_is_futile.flac", "size": 412345}],
 "result": {"link": "leadstinger://quip?server=https%3A%2F%2Fquip.example&clip=LeadStinger%2FS03E26_00-33-20_Resistance_is_futile.flac&title=Resistance%20is%20futile.&start=2&end=3.6&set=Borg",
            "clip": "LeadStinger/S03E26_00-33-20_Resistance_is_futile.flac", "start": 2.0, "end": 3.6}}
```

`GET /api/leadstinger/link` takes `clip` as `/api/clips/download/{path}` does (relative to
the clips library) and returns `{link, clip}`; without `start`/`end` the tile plays the
whole clip. A set file (`clip` ending `.lsset`) gets a link that opens it as a set of
tiles; it takes no `title`, `start`, `end` or `set` (400), since the set file names and
trims its own tiles. Open the link in a browser or with `open`/`xdg-open` on the machine with
LeadStinger.

### Hosted sets

The server keeps [LeadStinger](https://github.com/weckere/leadstinger) sets that apps pull
and push (M28, D-155). LeadStinger lists them, downloads one with its clips, and uploads
its changes or its own sets; an editor (a script, or the web app) changes them in place.
Nothing syncs by itself: every pull and every push is a request, and a revision number keeps two editors
from overwriting each other.

| Method | Path | Scope | Purpose |
|---|---|---|---|
| GET | `/api/sets` | `sets.read` | Every set's summary, by name. ETag. |
| POST | `/api/sets?name=` | `sets.write` | Upload a set file (the body): each set in it becomes a new hosted set. |
| POST | `/api/sets/new` | `sets.write` | `{name?, columns?}`: a new, empty set. |
| GET | `/api/sets/{id}` | `sets.read` | One set: summary, manifest, media list. ETag. |
| PUT | `/api/sets/{id}?base_revision=` | `sets.write` | Replace the set with the one set in a set file (the body). |
| DELETE | `/api/sets/{id}?base_revision=` | `sets.write` | Delete the set and its media. |
| GET | `/api/sets/{id}/media/{media}` | `sets.read` | One clip or picture, by content hash. Range, cacheable. |
| GET | `/api/sets/{id}/lsset` | `sets.read` | The set as a set file to download. |
| PUT | `/api/sets/{id}/manifest?base_revision=` | `sets.write` | Replace the manifest (the JSON body). |
| POST | `/api/sets/{id}/media?ext=` | `sets.write` | Add one clip or picture (the body) for a manifest to name. |
| POST | `/api/sets/{id}/tiles?title=&ext=&base_revision=` | `sets.write` | Add a tile playing the clip in the body, at the end. |
| PUT | `/api/sets/{id}/tiles/{tile}/file?ext=&base_revision=` | `sets.write` | Give tile `tile` (from 0) the clip in the body. |
| POST | `/api/sets/{id}/tiles/{tile}/id?base_revision=` | `sets.write` | Tile `tile`'s `hosted_id`, given one if it has none, for an action in another set to link to. |
| POST | `/api/sets/{id}/rename` | `sets.write` | `{name, base_revision?}`. |
| POST | `/api/sets/{id}/duplicate` | `sets.write` | `{name?}`: a copy, a new set at revision 1. |

A full-access token (`QC_API_TOKEN`, or a client paired without scopes) and a browser
behind the password gate may call all of them. `sets.read` and `sets.write` are
[scopes](#scopes) a paired app asks for; neither implies the other, so an editor asks for
both. Browser writes need the CSRF header, as every write does.

**What a hosted set is.** A LeadStinger set file (`.lsset`: a zip of `manifest.json` and
the files it names, format `leadstinger-set`, its `starter/README.md`) holding **one** set,
kept unpacked. Its manifest is LeadStinger's own:

```json
{"format": "leadstinger-set", "version": 3, "app": "LeadStinger 0.9",
 "sets": [{"name": "Bridge", "columns": 4, "rows": [2], "blanks": [[0, 3]],
           "tiles": [{"file": "media/9f86d0…b0f00a08.flac", "title": "Red Alert",
                      "hotkey": "q", "color": "red", "trim_start": 0.5,
                      "picture": "media/2c26b4…e7ae.png", "picture_fit": "fit"},
                     {"file": "media/fcde2b…4c9d.flac", "title": "Engage", "volume": 0.8}]}]}
```

- **Media by content.** A tile's `file` and `picture` name `media/<sha256>.<ext>`: the
  SHA-256 of the file's bytes, in lower-case hex, and its type (`flac`, `wav`, `png`, …).
  The same bytes always have the same name, so a client caches media by name across sets
  and revisions and fetches only names it hasn't got. `file` is `""` on an action tile.
- **Every field is kept.** The server reads only `format`, `version`, `sets`, the set's
  `name` and `tiles`, each tile's `file` and `picture`, and `theme_file`; everything else, a
  field LeadStinger adds next year included, is stored and handed back exactly as it came.
  An editor must do the same: change what it understands and send the rest back untouched.
- **One set per hosted set.** An action tile's `targets` name sets by their place in the
  file, so a target in the set itself says `"set": 0`.
- **Targets in other sets** are links to those hosted sets: `{"set": 1, "hosted_set":
  "<id>", "hosted_tile": "<tile id>"}` (plus the target's other fields, such as `offset`).
  `set` is any place but 0, so a reader that doesn't know links finds no such set in the file
  and passes the target over. `hosted_tile` is the `hosted_id` field of a tile there, which
  goes with the tile wherever it is moved; without it the target is every tile of the set.
  An editor sends `hosted_set`, `hosted_tile` and `hosted_id` back untouched, as any field.
  A write that lost a tile's `hosted_id` (LeadStinger drops fields it doesn't know) gets it
  back when the tile is still recognisable: the same clip and title, else a clip only one
  tile has. A link lost from the action itself is not put back.
- **The theme.** A set file that carries a user theme (`theme_file`, a `.lstheme` folder)
  keeps it as `theme/<name>.lstheme`; it travels only in the [download](#download-lsset).

**Summary** (in the list, and every write's reply):
`{id, name, revision, created, updated, tiles, bytes, format, version, linked_sets}`. `id` is 16
lower-case hex characters, fixed for the set's life. `revision` starts at 1. `created` and
`updated` are UTC ISO 8601 (`2026-12-11T18:32:04Z`). `tiles` counts the set's tiles and
`bytes` its media. `linked_sets` lists the ids of the other sets its actions reach into, gone
ones included.

**The revision rule.** Every change to a set's manifest adds 1 to its `revision`: a
replace, a manifest write, a tile added or given a new clip, a rename. Adding media
(`POST …/media`) doesn't, nor does giving a tile an id (`POST …/tiles/{tile}/id`) or reading. A write that names `base_revision` is refused
unless that is the set's revision now, with **`409`**
`{"detail": "Set … is at revision 4, not 3: …", "revision": 4}`; nothing is changed. The
client reads the set again (`GET /api/sets/{id}`), merges or asks its user, and writes again
with the new revision. `base_revision` is **required** for a replace (`PUT /api/sets/{id}`)
and a manifest write (the two that send a whole set), and optional (checked when given) for
the rest. Delete and rename without it act on whatever the set is now.

#### List

`GET /api/sets` → `{sets: [summary…], etag}`, sorted by name (then id). The `ETag` header
(also `etag` in the body) changes when any set is added, removed, renamed or changed; send it
back as `If-None-Match` to get `304` when nothing has.

#### One set

`GET /api/sets/{id}` → `{…summary, manifest, media: [{name, size}], links}`, with `ETag:
"<id>-<revision>"` (`If-None-Match` → `304`). `404` for an unknown id.

`links` says what the actions' targets in other sets are now, each once: `{hosted_set,
hosted_tile, state, set_name, tile, title}`. `state` is `ok`, `set_gone` (that set was
deleted, or was never on this server) or `tile_gone` (its tile was removed); `tile` is the
tile's place there now and `title` its title, both `null` for a whole set. A target whose set
or tile is gone stays in the manifest and does nothing. A set with links, or with a tile that
has a `hosted_id`, has a longer `ETag`, which also changes when one of those does.

#### Media

`GET /api/sets/{id}/media/{media}`: `media` is `<sha256>.<ext>` as the manifest names it
(without `media/`), or the bare hash. The reply is the file with its type
(`audio/flac`, `image/png`, …), `ETag: "<sha256>"` and `Cache-Control: private,
max-age=31536000, immutable`: a name never changes what it holds. `Range` requests answer
`206`. A clip the set no longer names is gone (`404`).

#### <a id="download-lsset"></a>Download as a set file

`GET /api/sets/{id}/lsset` → `application/x-leadstinger-set`, named `<set name>.lsset`: a
set file LeadStinger imports (File ▸ Import Set…, or `leadstinger-cli set.import`), its
clips named as LeadStinger names them (`Bridge/01 Red Alert.flac`, pictures under
`Bridge/pictures/`) and the manifest's paths rewritten to match. Uploading it again gives
the same manifest. The file holds the one set, so LeadStinger leaves out the actions' targets
in other sets.

`?linked=true` (CLI `sets.download --linked`) puts those sets in the file as well: this set
first, then every set its actions reach into, and those sets' in turn. The targets name
places in the file again, so the actions work in LeadStinger, and a file uploaded with
several sets comes back with its actions between them intact. Sets that only point *at* this
one aren't included: download from the set whose actions reach the others. The theme is this
set's; when the sets' `version` differs the file has the lowest.

#### Upload

`POST /api/sets` with a set file as the body (`application/octet-stream`; LeadStinger's
`.lsset`, any zip of a pack folder, or a QuipClipper set file) → `{sets: [summary…],
warnings: [text…]}`. Each set in the file becomes a hosted set at revision 1, in the file's
order. `name` names the set (a file with one set only; `422` otherwise). A set's name is 1
to 80 characters with no control characters (a longer one in an uploaded file is cut to 80;
a blank one becomes `Set`), and a name another set has already (compared without case) gets
a number: `Bridge 2`. A LeadStinger starter pack's
manifest (`leadstinger-starter`, or none) is stored as `leadstinger-set` version 3, which
means the same; an older `leadstinger-set` keeps its `version`, since LeadStinger reads
its hotkeys by it. Action targets in another set of the file become links to the hosted set
made from it ([above](#hosted-sets)). A target that names nothing in the file is dropped, and
`warnings` says how many; one that links to a hosted set this server doesn't have is kept,
with a warning.

`PUT /api/sets/{id}?base_revision=N` with a set file holding one set replaces the set: its
manifest, its media and its theme, under the same id, at revision N + 1 (`409` when stale).
Media the new set doesn't name are removed. Links from other sets keep pointing at it. The
reply is as for `POST`; `warnings` also says when the set's own links aren't in the file.

#### Edit

`PUT /api/sets/{id}/manifest?base_revision=N` with the whole manifest as the JSON body
(what `GET` gave as `manifest`, changed) → the summary at revision N + 1. The manifest must
hold exactly one set; `format`, when given, must be `leadstinger-set`; `version` defaults
to 3; the set's `name` follows the naming rule above (a taken one gets a number); each
tile's `file` and `picture` must be `""`, absent or a `media/<sha256>.<ext>` the set has
(`422` names the tile otherwise); `theme_file`, when given, must be the set's own
`theme/…`. After the write, media the manifest no longer names are removed. Order and
arrange tiles by ordering `tiles` and setting the set's `rows` and `blanks` (LeadStinger's
meaning: tiles per grid row, and blank slots as `[row, slot]`).

New clips and pictures go in first: `POST /api/sets/{id}/media` with the file as the body
→ `{media, file, size, sha256}` (`file` is the `media/…` value to put in the manifest). Its
type is told from its first bytes (FLAC, WAV, AIFF, Ogg, MP3, M4A, PNG, JPEG, GIF, WebP);
`ext` names it otherwise (`415` when it can't be told). The revision doesn't change. Media
no manifest names are removed by the next manifest write (or replace) of that set, so
upload them just before the write that names them; a write naming one that is gone is a
`422`.

Two shortcuts write the manifest for you: `POST /api/sets/{id}/tiles` adds a tile
`{file, title?}` at the end (→ the summary plus `tile`, its place, and `file`), and
`PUT /api/sets/{id}/tiles/{tile}/file` gives an existing tile a new clip, keeping every
other field of it (`404` for a tile that isn't there).

To point an action at a tile of another set, ask for that tile's id:
`POST /api/sets/{id}/tiles/{tile}/id` → `{id, revision, tile, hosted_id}`, and write
`{"set": 1, "hosted_set": id, "hosted_tile": hosted_id}` into the action's `targets`
([links](#hosted-sets)). A tile without an id is given one, which doesn't change the set's
`revision`: a copy read before can still be written, and the id is put back on its tile then.

`POST /api/sets/{id}/rename`
`{name, base_revision?}` renames the set; `POST /api/sets/{id}/duplicate` `{name?}` copies
it into a new set (default name: the same, numbered), whose actions reach into the same other
sets, while other sets' actions stay on the original; `DELETE /api/sets/{id}` →
`{deleted, name}`, and links to it from other sets then say `set_gone`.

`POST /api/sets/new` `{name?, columns?}` makes an empty set at revision 1 for an editor to
fill: `{"format": "leadstinger-set", "version": 3, "app": "QuipClipper", "sets": [{"name",
"columns", "tiles": []}]}`. `name` defaults to `Set` (a taken one gets a number), `columns`
(LeadStinger's row size, 1–12) to 5. The reply is its summary.

**The web app's set editor** (`#/sets/<id>`, M28) is such an editor: it reads the set
(`GET /api/sets/{id}`), uploads new clips (`POST …/media`), changes the manifest in the
browser and writes it whole (`PUT …/manifest?base_revision=N`) only when you press Save. Its
changes are those of `quipclipper sets.edit` (the same operations, in `setgrid.js` and
`setedit.py`): tile order, `rows`, `blanks`, and a tile's `title`, `emoji`, `color`,
`trim_start`, `trim_end`, `volume`, `muted`, `gain_db`, `fade_in`, `fade_out`, `loop`, `hold`,
`pausable`, `one_shot`, `mode` (kept as LeadStinger's older builds read it), `vamp`
(`[start, end]`, inside the trim and at least 0.05 s long, else LeadStinger drops it; a
`trim_start` moved into it cuts it), `markers` (`[{"name", "at"}]`, `at` in seconds into
the clip, in time order, each name once whatever its case), `picture` (`media/<sha256>.<ext>`, PNG, JPEG, GIF, WebP or
BMP) with its `picture_layer` (`underlay` or `overlay`, to the waveform), `picture_fit` (`fill`
or `fit`) and `picture_opacity` (0–1), all four written together and removed together as
LeadStinger does, `cues` (the clip's [subtitle lines](#subtitle-cues), in time order, at most
2000 of 500 characters and 200 words; an edited line keeps its first times in `source_timing`
`{start, end, words?}`, a line whose `words` were moved is `aligned`, a new one `added`, and a
retyped one loses `machine`; `cues_source` goes with the last line) and, on a tile without a clip,
`action` (`{"kind", "fade", "targets"}`: `kind` is `play`, `fade`, `stop`, `pause` or
`play_on`, `fade` 0–60 seconds, and a target's `offset` 0–3600 seconds, left out at 0). An
action tile's `targets` in the set itself are renumbered when tiles move. Every other field is sent
back as it came, links to other sets included.

#### Limits and safety

- One request body (a set file, a clip, a picture) may be at most `QC_SETS_MAX_MB` MiB
  (default 2048; the NixOS module's `sets.maxUploadMegabytes`, which sets nginx's body limit
  on `/api/sets` too). Bigger is `413`, before or while it is read; an empty body is `400`.
  `QC_SETS_MAX_MB=0` turns uploads off (`503`).
- A set file may hold at most 20,000 entries and 100 sets, each set at most 2,000 tiles;
  `manifest.json` at most 16 MiB. What the server reads out of one file counts against the
  same `QC_SETS_MAX_MB`, counted as it is unpacked, not as its headers claim: a zip bomb is a
  `413`, and a header that understates an entry makes it a damaged file (`422`).
- Only the files the manifest names are read, and none is ever written under its own name
  (clips and pictures land as `media/<sha256>.<ext>`), so a path in the zip can't reach
  outside the set. A manifest path that is absolute or climbs out (`..`) is refused (`422`),
  as are a file that isn't a zip, a manifest that isn't a LeadStinger set, and a tile whose
  file isn't in the zip. A refused upload leaves nothing behind.
- Writes go beside their final name and are renamed into place, and a whole set is built
  apart and swapped in, so a reader never sees half a change. A change cut short between the
  manifest and its record still counts as a new revision.

#### From cut lines

`POST /api/leadstinger/set` with `"hosted": true` also keeps the set it makes as a hosted
set: the finished job's `result.set` is its summary. The `.lsset` file in the clips library
and its download are made as before.

```bash
# Upload a set file, see it, download it back
curl -u api:$QC_API_TOKEN --data-binary @Bridge.lsset https://quip.example/api/sets
curl -u api:$QC_API_TOKEN https://quip.example/api/sets
curl -u api:$QC_API_TOKEN -OJ https://quip.example/api/sets/0f1e2d3c4b5a6978/lsset
# Edit the manifest, naming the revision it was read at
curl -u api:$QC_API_TOKEN -X PUT --data-binary @manifest.json \
  'https://quip.example/api/sets/0f1e2d3c4b5a6978/manifest?base_revision=3'
```

### Pairing

Protocol `quipclipper.pair/1`: an app gets a client token without anyone copying a secret.
The app sends only who it is; a person approves it in the web UI (the banner "LeadStinger on
laptop wants access, code 7F3K. Allow / Deny") or with the CLI (`pair.list`, `pair.approve`,
`pair.deny`); the app's next poll collects its token, once. `QC_PAIRING=0` turns every
`/api/pair…` route into `404` (clients already paired keep working).

| Method | Path | Who | Purpose |
|---|---|---|---|
| POST | `/api/pair` | the app (CSRF header, no token) | Ask for access: `{name, host, scopes?}` → `{id, code, poll_secret, expires_in}`. |
| GET | `/api/pair/{id}` | the app (`X-Pair-Secret`) | Poll: `pending`, `approved` with `token`, `client_id` and `scopes` (once), `denied` or `expired`. |
| GET | `/api/pair` | a person | The requests waiting: `{requests: [{id, name, host, code, address, user, user_name, created, expires_at, scopes}]}`. |
| POST | `/api/pair/{id}/approve` | a person | Let it in: `{status: "approved", client_id}`. |
| POST | `/api/pair/{id}/deny` | a person | Turn it down: `{status: "denied"}`. |
| GET | `/api/clients` | a person | The paired apps: `{clients: [{id, name, host, address, user, user_name, created, last_used, scopes}]}`. |
| DELETE | `/api/clients/{id}` | a person | Revoke one: `{removed: true\|false}`. |
| DELETE | `/api/clients/self` | the app (its client token) | Revoke its own token: `{removed: true}`; `401` without a client token. |
| GET | `/api/clients/check` | the password gate | `200 {client_id}` for a current client token, else `401`. |

"A person" is a browser request (the CSRF header on POST and DELETE) or the server's own
`QC_API_TOKEN`; a client token gets `403` there, so a paired app can't let others in or
throw them out. Times are UTC ISO 8601 with `Z`.

- **Asking:** `name` 1 to 60 characters, `host` 0 to 100; no control or invisible characters
  (line breaks, bidi overrides, zero-width joiners), else `422`. `id` is 22 URL-safe
  characters, `poll_secret` 43; `code` is 4 characters from `23456789ABCDEFGHJKMNPQRSTUVWXYZ`
  (no 0/O, 1/I/L), shown by the app and in the banner so the person can compare them.
  `expires_in` is 600 seconds. At most 5 requests wait at once and at most 10 new ones a
  minute come from one address (the caller's, below); past either, `429 {"detail": …}`.
- **Who is asking:** the banner says "From alex@example.com, 100.101.102.103", and Connected
  apps keeps it with the app. `address` is the caller's IP; `user` and `user_name` are the
  tailnet login and display name Tailscale serve names (`Tailscale-User-Login`/`-Name`),
  else `""` (a tagged device, or no Tailscale in front). Tailscale serve doesn't say which
  device. Only a trusted proxy is believed, at both hops, so a caller can't name itself:
  - **nginx** takes the client address from the last `X-Forwarded-For` entry and passes the
    `Tailscale-User-*` headers on only when its own peer is a proxy you list (the NixOS
    module's `nginx.trustedProxies`, the Docker image's `QC_TRUSTED_PROXIES`: addresses or
    CIDR networks, e.g. a Tailscale serve sidecar's address). From anyone else it blanks
    them and its peer is the caller. It sends the result as `X-Real-IP`.
  - **The backend** believes `X-Real-IP` and `Tailscale-User-*` only from a peer in
    `QC_FORWARDED_ALLOW_IPS` (default `127.0.0.1,::1`, where the NixOS module's nginx connects
    from; the module's `forwardedAllowIps` adds a non-loopback `listenAddress`; the Docker app
    image sets the private ranges, where the web container connects from; empty believes no
    one), or from any peer once the `QC_PROXY_SECRET` check passed. From anyone else the
    connection's own address is the caller. An IPv4 peer written IPv4-mapped (`::ffff:…`)
    counts as its IPv4 address. Names lose control and format characters and are cut at 200
    characters.
  - A front of your own in place of the bundled nginx must do the same on every route to
    `/api/pair`: set `X-Real-IP` to the caller and set (or blank) `Tailscale-User-Login` and
    `-Name`, or a caller's own headers pass through it.
- **Polling:** every 2 s, with `X-Pair-Secret: <poll_secret>`. An unknown id and a wrong or
  missing secret both answer `404`, so a poll reveals nothing. `approved` hands out the
  token once and the request is gone after that (a later poll is `404`); `denied` and
  `expired` answer for a minute, then `404`. An approval nobody collects is dropped with its
  client once the request has expired and a minute has passed since the approval.
- <a id="scopes"></a>**Scopes:** an app that needs only part of the API names it,
  `"scopes": ["index.file", "transcripts.read"]`, and its token opens only these routes:

  | Scope | Banner says | Routes |
  |---|---|---|
  | `index.file` | queue subtitle re-indexes | `POST` and `GET /api/index/file` |
  | `transcripts.read` | read transcripts | `GET /api/items/transcript` |
  | `transcribe` | transcribe audio it sends | `POST /api/transcribe`, and `GET` and `DELETE /api/jobs/{id}` for the jobs it started (another job is `404`) |
  | `search` | search the library's dialogue | `GET /api/search` (one file), `GET /api/search/folder` (folders), and `GET /api/library/roots`, so it can search the whole library by passing every root as a `path` (what the web app's Whole library does). Not the folder search's index routes, nor browsing. |
  | `jellyfin.play` | start playback on Jellyfin devices | `GET /api/jellyfin/sessions` (`all=1`: every client, with `can_play`) and `POST /api/jellyfin/play` |
  | `media.link` | make links a player such as VLC opens without a token | `GET /api/media/link` ([signed media links](#signed-media-links)); the links themselves need no token |
  | `play.receive` | play lines sent to this device | `GET /api/play/receive` and `POST /api/play/receive/{id}`, for the app's own [play target](#play-targets) only |
  | `play.send` | play lines on paired devices | `GET /api/play/targets` and `POST /api/play/targets/{id}` ([play targets](#play-targets)) |
  | `sets.read` | read the soundboard sets kept here | `GET /api/sets`, `GET /api/sets/{id}`, its `media/{media}` and its `lsset` ([hosted sets](#hosted-sets)) |
  | `sets.write` | add, change and delete the soundboard sets kept here | every write of the [hosted sets](#hosted-sets): `POST /api/sets`, `PUT` and `DELETE /api/sets/{id}`, and its `manifest`, `media`, `tiles`, `tiles/{tile}/file`, `tiles/{tile}/id`, `rename` and `duplicate` |

  plus what every client may do: `GET /api/health`, `GET /api/clients/check`,
  `DELETE /api/clients/self`, and pairing again (`POST /api/pair`, `GET /api/pair/{id}`).
  Anything else answers `403` with a `detail` naming what the token may do. The banner reads
  "Jellyfin on media-box wants to queue subtitle re-indexes and read transcripts, code …", and
  Settings ▸ Connected apps and `clients.list` show each app's scopes, or full access. No
  `scopes` (or `null`) asks for a full token, as before scopes existed; an empty list or an
  unknown scope is a `422`. `scopes` in the replies is a sorted list, or `null` for full
  access. Like any client token, a scoped one needs no `X-Quipclipper` header on its `POST`s,
  and passes the [password gate](#authentication) only for its scopes' routes.
- **Storage:** requests live in memory (a restart forgets them; the app asks again). Clients
  live in `state_dir/clients.json` (0600, written atomically): `{clients: [{id, name, host,
  address, user, user_name, token_sha256, created, last_used, scopes?}]}` (no `scopes`: full
  access; a `scopes` that isn't a list of known names opens nothing; the three caller fields
  are `""` for apps paired before QuipClipper kept them). The token itself is never stored. `last_used` is
  written at most once a minute.
- **Behind the password gate** (`QC_PASSWORD` / `passwordFile`), nginx lets exactly
  `POST /api/pair` and `GET /api/pair/<id>` through without the password (and, apart from
  pairing, [signed media links](#signed-media-links)). Listing, approving and denying stay
  behind it.

```sh
# The app's side
curl -s -X POST -H 'X-Quipclipper: 1' -H 'Content-Type: application/json' \
  -d '{"name": "LeadStinger", "host": "laptop"}' https://quip.example/api/pair
# {"id": "Qk…", "code": "7F3K", "poll_secret": "x6…", "expires_in": 600}
curl -s -H 'X-Pair-Secret: x6…' https://quip.example/api/pair/Qk…
# {"status": "pending"} … then {"status": "approved", "token": "qcc_…", "client_id": "V-2…"}
```

`/api/config` says whether a server pairs and who it is:

```json
{"pairing": true, "server_id": "8c1f0b2e…", "server_name": "nas", "link_server": "http://nas.local:8896"}
```

`server_id` is 32 hex characters made once and kept in `state_dir/server-id`, so an app can
tell that `nas.local:8896` and `192.168.1.20:8896` are one server. `server_name` is
`QC_SERVER_NAME`, else the name the LAN advertiser saw (in Docker the app's own host name is
the container's), else the host name without `.local`; at most 63 characters.

### LAN advertising

Opt-in (`QC_ADVERTISE=1`): `quipclipper-web advertise` announces the server over
mDNS/Bonjour until stopped, so LeadStinger can list it without anyone typing an address.

| Field | Value |
|---|---|
| Service | `_quipclipper._tcp.local.`, instance name `server_name` (dots become `-`) |
| Port | the port browsers use: `--port`, `QC_ADVERTISE_PORT`, else `QC_PUBLIC_URL`'s |
| TXT `v` | `1` |
| TXT `url` | the canonical base URL: `QC_PUBLIC_URL`, else `http://<host>.local:<port>` |
| TXT `id` | `server_id` |

It announces on the LAN interfaces only (not loopback, container bridges, VPNs or the
tailnet) and writes `state_dir/advertise.json` (`{url, name}`), which Send to LeadStinger
links fall back to; the file is removed when it stops. Docker runs it as its own service on
the host's network (multicast doesn't cross Docker's bridge); the NixOS module advertises
with Avahi instead (`advertise.enable`), and its record leaves out `id` (LeadStinger reads it
from `/api/config`). **Tailnet-only installs should not advertise.**

### Play targets

A paired app that plays the lines it is sent (M27), such as a TV app that opens them in VLC.
The target long-polls; a sender lists the targets and sends one a line through the server.
Design and security: [DESIGN_NOTES.md §18](DESIGN_NOTES.md#18-the-web-app-one-engine-cli-parity-the-redesign).

| Method | Path | Who | Purpose |
|---|---|---|---|
| GET | `/api/play/receive?wait=25&player=VLC` | the target: `play.receive` or a full token | Long poll. Calling it lists the app as a target. `{"request": {...}}` as soon as a line is sent to it, or `{"request": null}` after `wait` seconds. |
| POST | `/api/play/receive/{id}` | the target | What it did with request `id`: `{"ok": bool, "detail": "…"}` → `{"reported": true}`. |
| GET | `/api/play/targets` | a sender: `play.send`, a full token, `QC_API_TOKEN`, the web UI | `{"targets": [{"id", "name", "host", "player", "listening"}]}`: `listening` is `true` while a poll of that app is open. CLI `play.targets`. |
| POST | `/api/play/targets/{id}` | a sender | Play a file on target `id`: `{path, at?, subtitles?, track?}` → `{"target", "delivered": true, "result"}`. CLI `play.send`. |

**The target's side.** `GET /api/play/receive` with the app's own token (`X-API-Key` or
`Authorization: Bearer`):

- `wait`: seconds to hold the poll, `0` to `25` (more is taken as 25; default 25). `player`:
  a short label for the list, 1 to 20 characters with no control or invisible characters
  (`422` otherwise), e.g. `VLC`; optional.
- The app is listed as a target while a poll is open and for 45 s after one ends: poll again
  as soon as one returns. A newer poll from the same app ends an older one with
  `{"request": null}`. A poll whose connection closes ends at once and collects nothing.
- A request: `{"id", "path", "at", "subtitles", "track", "from"}`. `path` is the file's
  path on the server, under the media roots; `at` seconds into the file; `subtitles` a
  lower-case [language tag](#language-codes) (`eng`, `pt-br`) or `null`; `track` the embedded subtitle track (`s:N`) the line
  was found in (a search hit's `track`), or `null`; `from` who sent it ("LineFinder on iPhone", or the person's
  tailnet name or "QuipClipper" from the web UI). No link and no token: the app gets its
  own with `GET /api/media/link?path=<path>&subtitles=<subtitles>&track=<track>` (its
  `media.link` scope), as for a line it picked itself.
- Then `POST /api/play/receive/{id}` `{"ok": true, "detail": "Playing in VLC"}` (or
  `false` and why). `detail` at most 300 characters, no control characters. `404` for a
  request this app didn't collect, or one it already answered. The sender waits 10 s for
  it; a later answer is taken but nobody hears it.
- `403` for a token that can't receive (`play.send` only, the web UI, `QC_API_TOKEN`).
  `401` when the app is revoked, also ending a poll that is waiting.

**The sender's side.** In the list, `listening` says whether a poll of that app is open right
now. It is `false` in the moment between two polls and for the 45 s an app stays listed after
its last one, so a sender may still try such a target: the send waits for its next poll.

`POST /api/play/targets/{id}` takes `POST /api/jellyfin/play`'s fields less `session`:
`path` (a file under the media roots), `at` (seconds, `≥ 0`, default `0`), `subtitles` (a [language tag](#language-codes), sent lower-case), `track` (`≥ 0`). The path is
checked before anything is queued: `403` outside the media roots, `404` not a file, `400`
for a YouTube item, an audiobook chapter or a `subtitles` that is no language tag, `422`
another bad field. Then:

- `404` no such target (never listed, stopped listening, or revoked).
- The request waits up to 10 s for the target's poll to collect it; if none does, `409`
  "`<name> on <host>` isn't listening", and the request is dropped, never delivered late.
  A newer send to the same target replaces a request still waiting: the older send gets
  `409` "A newer play request replaced this one on `<name>`".
- Collected: `200` `{"target": {id, name, host, player, listening}, "delivered": true,
  "result": {"ok": bool, "detail": "…"}}` once the target reports (`listening` is always
  `true` here), or `"result": null` when it hasn't within 10 s of collecting it. A poll
  whose connection had closed collects nothing. A device that vanished without closing it
  (power cut, network gone) can't be told from a live one until the connection times out,
  so `"result": null` doesn't prove that the target got the request.
- `429` after 20 sends in a minute from one sender (an app, or the web UI).

```json
{"target": {"id": "Xb3kq9Lw0aZ1", "name": "LineFinder", "host": "Living room TV",
            "player": "VLC", "listening": true},
 "delivered": true, "result": {"ok": true, "detail": "Playing in VLC"}}
```

Targets live in memory: a restart forgets them until their next poll. Revoking an app removes
its target at once.

### Now playing (Jellyfin)
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/jellyfin/sessions?all=` | What each Jellyfin client is playing or has paused, its playhead and the file in the library; with `all=1`, every client, for Play on…. |
| POST | `/api/jellyfin/play` | Play a library file on a Jellyfin client from a time (Play on…, M22). |

Needs `QC_JELLYFIN_URL` and an API key (503 without them; 502 when Jellyfin can't be
reached or refuses the key). The reply, newest report first:

```json
{"sessions": [{"id": "5f2…", "user": "alex", "device": "Living room TV", "client": "Jellyfin Android TV",
  "item_id": "a41…", "type": "Episode", "title": "The Best of Both Worlds", "series": "Star Trek: TNG",
  "season": 3, "episode": 26, "year": 1990, "duration": 2716.4,
  "position": 2003.1, "reported_position": 1998.0, "reported_at": "2026-10-20T01:02:03.123456Z",
  "paused": false, "jellyfin_path": "/shows/Star Trek TNG/Season 3/S03E26.mkv",
  "path": "/srv/shows/Star Trek TNG/Season 3/S03E26.mkv", "note": null}]}
```

`position` is the playhead in seconds: the client's last report (`reported_position`,
sent about every 10 s while playing) plus the time since (`reported_at`), at most 30 s
more; a paused client is exact. `path` is the file under the media roots
(`QC_JELLYFIN_PATH_MAP` turns Jellyfin's paths into them), or `null` with a `note` saying
why. Sessions with nothing playing are left out. To clip the line just heard, take the
cue at or before `position` from `/api/items/subtitles` and `POST /api/clip` it; the CLI's
`clip.nowplaying` does exactly that. Each session also has `art`, its poster
(`{"id", "type", "tag"}`, the series' for an episode; see the image proxy below), or `null`.

Every session also says whether QuipClipper can start something on it: `can_play` is true
when the client takes remote control from Jellyfin (`SupportsRemoteControl`) and can be
told to play video or audio (`media_types`, Jellyfin's `PlayableMediaTypes`); otherwise
`control_note` says why. `last_active` is Jellyfin's `LastActivityDate`. **`all=1`** adds
the clients with nothing playing (`"idle": true`, with only `id`, `user`, `device`,
`client`, `can_play`, `control_note`, `media_types` and `last_active`), after the playing
ones, most recently active first. It reaches back a day for clients that can be controlled
(a TV app parked on its home screen keeps its connection open for hours) and the usual
10 minutes for the rest, so an Infuse session from this morning isn't listed.

| Client (checked 2026-10-26) | `can_play` |
|---|---|
| Jellyfin Web 12.2 (a browser) | yes: plays from `at`, and seeks when already on the file |
| Jellyfin Android TV 0.19 (a Sony TV) | yes |
| Wholphin 1.0.9 (a Sony TV) | no: it reports remote control (commands `DisplayMessage`, `SendString` only) but ignores PlayNow, so it is named as one that can't |
| Infuse 8.5 (Apple TV) | no: it reports no remote control and no commands |

Sessions with no user (another app's API key talking to Jellyfin) are left out.

**`POST /api/jellyfin/play`** `{"session": "5f2…", "path": "/srv/shows/…/S03E26.mkv",
"at": 1233.5}` starts the file on that client `at` seconds in (Jellyfin's `PlayNow` with
`startPositionTicks`). A client already playing that file seeks there instead (`Seek`, and
`Unpause` when it was paused). `session` is a session id from `?all=1`, or part of a
device, user or client name that only one controllable client has (`"firefox"`); `at`
defaults to 0. The file is found in the path index (below), so it must be one Jellyfin has
scanned. The reply:

```json
{"session": "5f2…", "device": "BRAVIA 4K VH2", "client": "Android TV", "item_id": "a41…",
 "title": "The Best of Both Worlds", "path": "/srv/shows/…/S03E26.mkv", "at": 1233.5,
 "command": "play"}
```

`command` is `play` or `seek`. Errors: **404** when the file isn't there or Jellyfin
doesn't know it, or no client matches `session` (or it closed meanwhile); **409** when the
client can't be controlled (Infuse) or can't play that kind of media (an audio-only client
and an episode); **400** when a name matches several controllable clients (the detail lists
their ids); 502 and 503 as above. The web UI starts one second before the line (or at the
selection's in point when Before pads more), so the first word isn't lost while the TV
starts.

**Subtitles on play (M27).** Add `"subtitles": "eng"` (any [code of the
language](#language-codes): `es` finds the stream Jellyfin lists as `spa`) to turn that language's
subtitles on once the file plays, and `"track": 3` to name the embedded subtitle track
(`s:N`: a search hit's [`track`](#where-a-line-came-from)) the line was found in. A tag with
a region or script (`pt-BR`, `zh-Hant`, `es-419`) turns on that one, or another of the language
when the file has none of it. Without `subtitles` nothing changes. With it, the server first waits, up to 15 s (asking every 0.5
s), until the client is really playing the file. After a play, the file must be its
now-playing item, not paused, with a position that has moved between two looks, and it must
have gone on playing for 2 s since. A client lists the file at once, and reports a moving
position a little before its player has the file's tracks; a subtitle command then fails,
and Jellyfin for Android TV turns subtitles off over it. After a seek it only has to list
the file. If a full stream in that language (not forced-only, nor of another region: `pt-PT` for
`pt-BR`) is already on (`PlayState.SubtitleStreamIndex`), nothing is sent, unless the region
or script was asked for, the file has it, and the stream that is on doesn't say it is that one
(`por` for `pt-BR`). Otherwise the server sends Jellyfin's
`SetSubtitleStreamIndex` general command (`POST /Sessions/{id}/Command`) with the stream's
Jellyfin `Index` in the media source that is playing. It then waits up to 4 s for the client
to report that stream on, and sends the command again if it doesn't, three times at most.
The stream is, in order: the `track`'s (the N-th embedded subtitle stream) when it is in
that language or untagged; else, with no `track`, the subtitle file next to the media in
that language (`find_sidecar`, matched to Jellyfin's external stream by file name, whatever
language Jellyfin gives it); else the
language's best stream by the ranking search uses to pick a file's track (`best_track`: text
above image, full dialogue above SDH above commentary, ties to the first), never a
forced-only one, so play turns on the subtitles search read. The reply then carries:

```json
"subtitles": {"set": true, "index": 5, "language": "eng", "title": "English - SRT",
              "match": "track", "note": null}
```

`set` true means confirmed: the client reported the stream on, or a full stream in that
language was already on. In that last case `index` is the stream that was on and `note`
says it was left as it was. `match` is `track`, `sidecar` or `language` (how the stream
was chosen). Subtitles never fail the play. When they can't be set, `set` is false and
`note` says why:

- the client doesn't list `SetSubtitleStreamIndex` in its supported commands;
- it didn't start playing within 15 s;
- the file has no such stream;
- Jellyfin refused the command;
- the client still didn't report the stream on after the last command. Then `index` and
  `match` name the stream that was sent.

The longest a play with subtitles takes is about 23 s: a client that starts late gets fewer
commands. `note` is also set, with `set`
true, when the `track` named wasn't in that language and the language's best one was
used. A `subtitles` that isn't a [language tag](#language-codes) is a 400, and nothing is
played.

**What the web UI's Play on… sends**, here and to a play target, for a line found in:

| The line's `source` | `track` | `subtitles` |
|---|---|---|
| `embedded` | the hit's | the track's language (`subtitle_tracks` in `GET /api/items`), else the server's first (`QC_SUBTITLE_LANGS`) |
| `sidecar` | | the language in the file's name, with its script and region (`movie.de.srt`: `de`, `movie.pt-BR.srt`: `pt-br`), else the server's first |
| `machine` | | neither is sent: the line is in none of the file's subtitles, so the player's own choice stands |
| none given | | the server's first |

For the workspace's selection or playhead it is the track picked under **Subtitles** (or, for
a sidecar, the server's first language), and nothing for a file without subtitles. The CLI
sends what `--track` and `--subtitles` say.

#### Language codes

Wherever a subtitle language is asked for (`subtitles`, `langs`, `QC_SUBTITLE_LANGS`), any
code of the language will do, and so will any code in a file's name, in a track's tag or in
Jellyfin: `de`, `deu` and `ger` are one language, and so are `zh`, `zho`, `chi` and `cmn`. Case
and region or script subtags don't count (`pt-BR` finds `por`); when several subtitles are in
the language, the region or script asked for comes first. Every language with a two-letter code
is known. A tag that isn't (`english`, `tlh`) matches when either one starts with the other.

`subtitles` (`POST /api/jellyfin/play`, `POST /api/play/targets/{id}`, `GET /api/media/link`)
takes a tag written as BCP 47 writes one, in any case: a language, then a script, a region (two
letters or three digits) and variants if need be, joined by hyphens, at most 35 characters:
`es`, `spa`, `pt-BR`, `zh-Hant-TW`, `es-419`. Anything else (`e n`, `pt_BR`, `es-41`) is a `400`
that says so. Whether the language exists isn't checked.

### Titles and artwork (Jellyfin)
| Method | Path | Purpose |
|---|---|---|
| GET | `/api/jellyfin/lookup?path=` | What Jellyfin knows about a library file or folder, and the values its clip names get. |
| POST | `/api/jellyfin/index` | Rebuild the path index now; returns `{index}` (its status, as below). |
| GET | `/api/jellyfin/image/{item_id}?type=Primary\|Thumb&w=&tag=` | An item's poster (`Primary`) or still (`Thumb`), at most `w` px wide (default 300, capped at 800), through the server so the API key stays there. |

The server keeps a **path index**: one listing of every movie, episode, track and
audiobook in Jellyfin (`GET /Items?Recursive=true`, read in pages of 5,000), mapped
through `QC_JELLYFIN_PATH_MAP` onto the media roots and cached in
`QC_STATE_DIR/jellyfin-index.json`. It is built when the server starts and rebuilt in the
background once an hour old; lookups never wait for Jellyfin. A file it doesn't hold
(Jellyfin hasn't scanned it, or its folder has no path map entry) gets the names parsed
from its path, as before.

**With `QC_JELLYFIN_PATH_MAP` unset, the map is derived** each time the index is built: for
each folder of each Jellyfin library (`/Library/VirtualFolders`), a few of its files' paths,
and the folder here under which the same relative path exists. It looks in each media root
and the clips folder, in a folder Jellyfin's path holds below the library's folder (Jellyfin's
`/data` over a root that is its `/data/movies`), and in a root's subfolders (`/movies` onto a
root's `movies` folder). A pair is kept only when every sample found agrees, and a pair found
below one of the library's subfolders needs two. A build that finds nothing at all (a mount
missing for a moment) keeps the map it had. Now playing,
Play on…, the clips scan and the Jellyfin plugin's re-index requests use the same map. An
explicit map always wins. `index.path_map` says which: `{"source": "explicit" | "derived" |
"none", "pairs": [[theirs, ours], …], "unmatched": [library folders nothing was found for]}`
(`unmatched` only when derived; `none` until the first build).

```json
{"path": "/srv/shows/Star Trek TNG/Season 3/S03E26.mkv", "known": true,
 "item": {"id": "a41…", "type": "Episode", "title": "The Best of Both Worlds",
   "show": "Star Trek: The Next Generation", "season": 3, "episode": 26, "year": 1990,
   "provider_ids": {"Tvdb": "…", "Imdb": "…"}, "jellyfin_path": "/shows/Star Trek TNG/Season 3/S03E26.mkv",
   "art": {"id": "a41…", "type": "Primary", "tag": "21d…", "wide": true}},
 "naming": {"title": "The_Best_of_Both_Worlds", "show": "Star_Trek_The_Next_Generation",
   "season": "03", "episode": "26", "year": "1990", "folder": "Star_Trek_TNG"},
 "index": {"built": "2026-10-21T01:00:00Z", "files": 25992, "folders": 2711, "building": false, "error": null,
   "path_map": {"source": "explicit", "pairs": [["/shows", "/srv/shows"]]}}}
```

For a folder, `item` is the show, season or movie it holds (`type` `Series`, `Season` or
`Movie`) and `naming` is `null`. `art.wide` marks a 16:9 still rather than a 2:3 poster.
The same `{id, type, title, …, art}` rides on library rows (`/api/library/browse`,
`/api/library/search`) and `/api/items` as `jellyfin`, when Jellyfin knows the file or
folder. The image proxy takes Jellyfin item ids and image tags (32 hex digits) only, passes
on JPEG, PNG, WebP and GIF only, and with `tag` is cached by the browser for good (a new
image gets a new tag); without it, for a day.

**The clips library scan:** with a Jellyfin library whose folder is the clips folder (or
holds it; it needs a path map entry like the media folders), each clip or LeadStinger set
that lands there asks Jellyfin to scan that library (`POST /Items/{id}/Refresh`), ten
seconds after the last one, so a batch is one scan and new clips show up on the TV.

### Bookmarks & meta
| Method | Path | Purpose |
|---|---|---|
| GET/POST | `/api/bookmarks` | List (optionally filtered by `?path=`) / create bookmarks. |
| PATCH/DELETE | `/api/bookmarks/{id}` | Edit / delete one. `DELETE /api/bookmarks` clears all. |
| GET | `/api/health` | Liveness + tool presence (no auth-secret required; this build's `commit` (a dev build from the NixOS module or a Docker build from a checkout, else `null`), `dev`, `build` (`"dev build 2da1479, ahead of 0.5.1"`, or the version) and `install` ([updates](#check-for-updates)); `tools` includes `whisper-cli` while transcription is on), `jellyfin` (Now playing, titles and artwork configured) and, while [machine transcription](#machine-transcription) is on, `transcribe`: `{enabled, available, engine, binary, models: [{name, size, present}], default_model, threads, max_threads, vad, language}`. |
| GET | `/api/config` | Non-secret config the UI needs, including `public_url` (`QC_PUBLIC_URL`, or `null`), `link_server` (the server [Send to LeadStinger links](#send-to-leadstinger-links) name for this request, or `null`), `jellyfin` (true when Now playing is configured), `play_targets` (true when an app is paired with `play.receive`: Play on… lists [play targets](#play-targets); the web page keeps this current from `GET /api/clients`), [pairing](#pairing)'s `pairing`, `server_id` and `server_name`, and, while [machine transcription](#machine-transcription) is on, `transcribe` (`{available, models, default_model, threads, language}`). |

### Check for updates

Whether a newer release than this build is out on GitHub (M24). Nothing here updates
anything; see [DEPLOY.md](DEPLOY.md#checking-for-updates) for what a check sends.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/update` | The last answer, from the state dir (it never asks GitHub). |
| POST | `/api/update/check` | Ask GitHub now (each request to GitHub gives up after 10 s; a dev build's first check makes two) and return the same shape. GitHub unreachable or rate-limited is an `error` in a 200 reply; the last good answer stays. While a check is already running, this returns the last answer at once. |
| PUT | `/api/update/settings` | `{"daily": true\|false}`: the daily check for this server. Once set, it wins over `QC_UPDATE_CHECK`. |

```json
{
  "current": {"version": "0.5.1", "commit": "2da1479c…", "short": "2da1479", "dev": true,
              "install": "nixos", "label": "dev build 2da1479, ahead of 0.5.1"},
  "latest": {"version": "0.6.0", "tag": "v0.6.0", "name": "QuipClipper 0.6.0",
             "url": "https://github.com/weckere/quipclipper/releases/tag/v0.6.0",
             "published_at": "2026-11-01T10:00:00Z"},
  "state": "update_available",
  "update_available": true,
  "checked_at": "2026-11-02T08:00:00+00:00",
  "attempted_at": "2026-11-02T08:00:00+00:00",
  "error": null,
  "daily": true, "daily_source": "default", "next_check": "2026-11-03T08:00:00+00:00",
  "how_to_update": {"install": "nixos",
                    "summary": "This is a NixOS install: update the quipclipper flake input, then rebuild.",
                    "commands": ["nix flake update quipclipper",
                                 "sudo nixos-rebuild switch --flake .#<host>"]}
}
```

`state` is `update_available`, `up_to_date`, `ahead` (this build is newer than the latest
release) or `unknown` (no check has had an answer). A dev build's version is the release
it is based on, so `update_available` means a release newer than that base. `checked_at`
is the last check that got an answer; `error` (`{message, kind, retry_at}`, `kind` one of
`unreachable`, `rate_limited`, `no_release`, `http`) says why the latest attempt didn't.
`daily_source` is `setting` once someone set the daily check, else `default`
(`QC_UPDATE_CHECK`); `next_check` is `null` while it is off. CLI: `update.status`,
`update.check`, `update.settings`.

## Clips library contract

**Version `quipclipper.clips/1`** (the listing's `contract` field). LeadStinger's
QuipClipper browser builds on it, so within a version fields are only ever added: a client
ignores fields it doesn't know, and a removal or a change of meaning bumps the version.
Authentication is the API token as everywhere ([above](#authentication)); nothing here
writes except the backfill.

### `GET /api/clips`

| Param | Default | Meaning |
|---|---|---|
| `folder` | the library's top | A folder of the clips library (relative; it can't leave the library: 403; missing: 404). |
| `recursive` | `false` | `true`/`1`: every clip and set under `folder`, not just its own files. |
| `q` | — | Only entries with **every word** of it (case-insensitive, `_` counts as a space) in the file name or path, the line (`meta.cue`), the source's name, the Jellyfin show or title, a set's name or its tiles' titles. |
| `kind` | — | `audio`, `video`, `gif`, `image` or `set`. |
| `since` | — | A `cursor` from an earlier listing: only entries added after it. A malformed cursor is 400. |
| `sort` | `name` | `name` (by path in the library) or `newest` (newest first). |

The reply (an `ETag` header carries `etag`; send it back as `If-None-Match` and an unchanged
listing answers `304` with no body):

| Field | Meaning |
|---|---|
| `contract` | `"quipclipper.clips/1"`. |
| `folder`, `recursive` | As asked. |
| `folders` | The folder's own subfolders that hold clips or sets (names). |
| `clips` | The entries (below), sorted by `sort`. |
| `count` | How many entries. |
| `cursor` | `v1.<n>`: the newest entry's time (the newest file of this listing's `folder`/`recursive`/`q`/`kind`, never older than `since`). Pass it as `since` to poll for new clips. It follows the file's modification time, so a re-cut clip counts as new; backfilling a sidecar doesn't. A clip QuipClipper cuts is listed only once the file and its sidecar are both written, stamped with that moment, so a poll never sees a half-written clip or one without its `meta`. A file copied into the library keeping an older modification time isn't new to a cursor: list without `since` to catch up. |
| `etag` | Changes when any listed file or its sidecar changes (or the folders do). |

A clip is any file a cut writes: `.mkv`, `.mp4`, `.m4v`, `.webm`, `.gif`, or audio as
`.flac`, `.wav`, `.mka`, `.mp3`, `.ogg`, or a lossless cut's codec-matched `.m4a`, `.ac3`,
`.eac3`, `.opus`, `.dts`, `.thd`; plus still frames (`.png`, `.jpg`) and `.lsset` sets.

Each entry:

| Field | Meaning |
|---|---|
| `name` | The file name. |
| `clip` | Its path in the clips library: what `/api/clips/download/{path}` and `/api/clips/stream/{path}` take. |
| `folder` | The folder it is in, relative to the library (`""` at the top). |
| `kind` | `audio`, `video`, `gif`, `image` (a still frame) or `set` (a LeadStinger `.lsset` set file). |
| `title` | A display title: the line (`meta.cue`) for a clip, the set's name for a set, else the file name with `_` as spaces. |
| `size`, `mtime`, `modified` | Bytes; modification time (Unix seconds, and ISO 8601 UTC). |
| `download_url` | The file (as it is). With `QC_CLIPS_URL_PREFIX` it points at the front proxy. |
| `stream_url` | Inline playback with Range (a picture: the picture); `null` for a set. |
| `flac_url` | `/api/clips/download/{clip}?as=flac` for `audio` and `video` clips, else `null`. |
| `link` | A deep link that opens the clip in the workspace (with `QC_PUBLIC_URL`; not for sets or pictures). |
| `path` | The file's path on the server. |
| `meta` | The clip's metadata sidecar (below), or `null` when it has none yet. |

### The metadata sidecar

Every file QuipClipper writes into the clips library (a clip job, a batch export,
clip.nowplaying, Send to LeadStinger, a set file) gets `.<file name>.qc.json` beside it.
It's a dot-file, so listings, the library browser and Jellyfin skip it. Clips cut before
sidecars existed get one from `POST /api/clips/backfill` (`clips.backfill`), marked
`"backfilled": true`; fields it can't know are `null` or missing, so treat every field but
`schema`, `version`, `file`, `kind` and `created` as optional.

| Field | Meaning |
|---|---|
| `schema`, `version` | `"quipclipper.clip-meta"`, `1`. A new version only adds fields. |
| `file` | The clip's file name. |
| `kind` | `audio`, `video`, `gif`, `image` or `set`. |
| `origin` | `clip` (a clip job), `still` (a still frame), `leadstinger.quip` (Send to LeadStinger), `leadstinger.set`, or `backfill`. |
| `created` | When it was cut (ISO 8601 UTC). |
| `source` | `{path, name, url}`: the source as QuipClipper names it (a library path, a `yt:` or EPUB ref), its display name (the movie or show), and a YouTube page URL. Backfill adds `stem`, the source name read from the clip's folder or file name. |
| `line` | `{start, end}`: the line's span in the source, in seconds. |
| `clip` | `{start, end}`: the span cut from the source (the line plus its padding). |
| `padding` | `{before, after}`: seconds of handle audio either side of the line. |
| `trim` | `{start, end}`: where the line sits inside the clip file, in seconds. Use it as `quip.import`'s `start`/`end`. (A lossless video cut starts on the keyframe before, so for those it is approximate.) |
| `at` | Still frames only: the frame's time in the source, in seconds. They have no `line`, `clip`, `padding`, `trim` or `cues`. |
| `cue` | The line's text. |
| `cues` | The subtitle lines inside the clip file, in order: see [Subtitle cues](#subtitle-cues). Missing when the source has no subtitles, and on backfilled clips. |
| `cues_source` | Which subtitles `cues` came from: see [Subtitle cues](#subtitle-cues). Present exactly when `cues` is. |
| `codec`, `channels`, `sample_rate`, `video_codec`, `duration` | From ffprobe after the cut (the first audio stream). |
| `jellyfin` | `{id, type, show, season, episode, title, year}` when Jellyfin knows the source, else `null`. |
| `lossless`, `audio_format`, `burned_subs`, `burn_size`, `burn_position`, `crop`, `crop_at`, `resolution`, `quality`, `set`, `split`, `size` | The cut's options (`burned_subs` only as `true`, on a clip or still with its subtitles in the picture; `burn_size` and `burn_position` as the request gave them, only on one that did; `crop` and `crop_at` as the request gave them, only on a cropped one; `resolution` and `quality` likewise, only when the request had them), the LeadStinger set a sent line went to, whether a channel split wrote it, its size in bytes. |
| `burned_lines` | The lines drawn into the picture, only when the request sent its own (`burn_lines`): `[{start, end, text}]` in the clip file's seconds, as `cues`, which still holds the source's. On a still, `[{text}]`. |
| `name`, `items` | Sets only: the set's name and its tiles (`title`, `notes`, `source`, `line`, `padding`, `trim_start`, `trim_end`, and `cues` + `cues_source` when the tile has subtitles). |
| `parsed` | Backfill only: `{season, episode, year}` read from the names. |

### Subtitle cues

A clip cut from a source with subtitles carries them: `cues` holds every subtitle line that
overlaps the span cut (the line and its padding), and `cues_source` says which subtitles
those are. They are the lines search reads for that source: the subtitle track chosen in the
workspace (the request's `track`), else the best one (a sidecar file first, then the best
embedded track), with machine-transcript lines mixed in where transcription is on.
LeadStinger stores them with the tile, searches them and lets you move the words onto their
audio. A clip's cues have no word timings; [`POST /api/transcribe`](#transcribing-audio-an-app-sends)
gives them for audio sent to it.

Each cue is `{start, end, text}`, plus `machine: true` for a line a speech-to-text model
heard:

| Field | Meaning |
|---|---|
| `start`, `end` | Seconds **inside the clip file**: the same frame as `trim` (0 is the clip's first sample; a lossless video cut that starts on an earlier keyframe is off by the same amount `trim` is). A line that starts before the cut or ends after it is clamped to the file, `[0, duration]`. |
| `text` | The line as search reads it: one line of text (a caption's lines joined by a space, formatting tags removed). |
| `machine` | `true` for a machine-transcript line; missing otherwise. |
| `words` | `[{start, end, text}]` word timings, in the same frame, only from a source that really has them: whisper.cpp's, in [`POST /api/transcribe`](#transcribing-audio-an-app-sends)'s result. A clip's cues never carry it (subtitles have no word timings); treat it as optional. |

`cues_source` is `{kind, lang, …}`; `lang` is the language code the source gives, or `null`:

| `kind` | Also | The subtitles |
|---|---|---|
| `sidecar` | `path`: the subtitle file's name | A subtitle file next to the source (`movie.en.srt`). |
| `embedded` | `track`: the subtitle track (`s:N`) | A text subtitle track inside the source. |
| `machine` | `path` for a machine sidecar file | A machine transcript (stored, or a `*.whisper.*` file next to the source) when the source has no subtitles of its own. |
| `youtube` | `auto`: `true` for YouTube's automatic captions | A YouTube video's stored transcript. |
| `epub` | `segment`: the chapter segment | An EPUB 3 audiobook's synced text. |

A source with **no subtitles** gives no `cues` and no `cues_source` (the fields are missing);
a source with subtitles but no line inside the cut gives `cues: []`. Each file of a channel
split carries the same cues (cut to that file's length). A clips-library file sent on (into
a set) keeps the cues of its own sidecar. `GET /api/clips` passes both fields on in `meta`
unchanged.

### `GET /api/clips/download/{path}?as=flac`

Converts the clip (no cut) to FLAC, in the format of a whole-mix FLAC clip: the first audio stream, every
channel kept (a 5.1 clip stays 5.1), `audio/flac`, saved as `<stem>.flac`. The result is
cached in the state folder by the clip's path, modification time and size, so a second
download is instant and a re-cut clip converts again (its old copy goes an hour later).
The copies are kept under 4 GB in all, the least recently downloaded going first, and two
conversions run at a time. A FLAC clip
comes as it is. A set file or a GIF is `400`; a clip ffmpeg can't convert (no audio) is
`422`. The same path checks as without `as` (outside the library: 403).

### `POST /api/clips/backfill`

A job (follow it at `/api/jobs/{id}`). For every clip and set without a sidecar it writes
one from ffprobe, the file name (source, timestamp, line) and, when the source's name
matches one file Jellyfin knows, Jellyfin's show and episode. A sidecar left behind by a
clip moved outside QuipClipper is re-attached to the file with the same name and size; one
whose clip is gone is deleted, and so are FLAC copies of deleted clips. The job's `result`
counts them (`clips`, `written`, `kept`, `reattached`, `pruned`, `jellyfin`, `errors`,
`flac_pruned`). Safe to run again.

```bash
# Everything new since the last poll, newest first, with its metadata
curl -s -u "api:$TOKEN" "$BASE/api/clips?recursive=1&sort=newest&since=$CURSOR" \
  | jq '.cursor, (.clips[] | {clip, kind, title, show: .meta.jellyfin.show, trim: .meta.trim})'
# A clip as FLAC for LeadStinger
curl -s -u "api:$TOKEN" -OJ "$BASE/api/clips/download/LeadStinger/a_00-01-05_Engage.mka?as=flac"
```

## Deep links

Every view of the web app has a URL, so a page survives a reload, can be bookmarked or sent
to someone, and Back / Forward move between views. The route lives in the fragment, so the
server and nginx see only `/`:

| Route | Opens |
|---|---|
| `#/library?path=…` | A folder (no `path`: the library home). |
| `#/search?q=…&scope=library` | Dialogue search across the whole library. |
| `#/search?q=…&scope=folder&path=…` | Dialogue search in a folder (`path` repeats for several). |
| `#/search?q=…&scope=item&path=…` | Search in one file: the workspace with its Matches tab. |
| `#/item?path=…&t=…[&sel=A-B][&track=N]` | The workspace: seeks to `t` seconds, selects the lines covering `A`–`B`, shows subtitle track `N`. |
| `#/bookmarks` | Every bookmark. |
| `#/clips?folder=…` | The clips library (or one of its folders). |
| `#/nowplaying` | What Jellyfin is playing: the file at its playhead when one client is playing, else the Now playing card (a note over the library when nothing is playing). |

Values are percent-encoded (`/` and `:` are left as they are) and times are seconds with up
to three decimals, e.g.
`https://quip.example/#/item?path=/media/Movies/T2%20(1991)/T2.mkv&t=3621.2&sel=3621.2-3624.8`.
A path outside the roots, or one that no longer exists, opens the library with a message
instead. **Copy link** in the workspace (the selection, else the playhead) and on a search hit
copies one. A link names lines, not a cut: `sel` is the unpadded range and selects the lines
covering it, so Before / After and in and out points set on the waveform stay with the
person who set them; `GET /api/items/link` and the `link` fields build them from `QC_PUBLIC_URL`, and
the CLI's `item.link PATH --at T --sel A-B` prints one.

## `POST /api/clip` body

Minimal: a `path` plus a range — either `start` (with optional `end`) **or**
`query` (with `match_index`). Everything else has sensible defaults (mirrors the
CLI).

| Field | Default | Notes |
|---|---|---|
| `path` | — | **Required.** Media path, `<epub>#seg=N` for an audiobook chapter, or `yt:<video-id>` for a YouTube source. |
| `start`, `end` | — | Explicit time range (seconds). `start` with no `end` = to EOF. |
| `query`, `match_index` | —, `0` | Search-based range: cut the Nth match of `query`, counted as `GET /api/search` counts with the same `track`, `min_score` and `max_span`. |
| `min_score`, `max_span` | `60`, `3` | The search `match_index` counts in (0–100, 1–10), as on `GET /api/search`: pass the values that search used. |
| `cue_text` | — | Matched dialogue for the `{cue}` naming token when clipping by `start`/`end` (search-based clips derive it). |
| `kind` | `"video"` | `audio` \| `video` \| `gif`. |
| `lossless` | `true` | `false` re-encodes (frame-exact video / MP3 audio). |
| `before`, `after` | `2.0` | Padding (s) around the line, 0–60. |
| `track` | auto | Subtitle track (s:N) for the search. |
| `audio_tracks` | all | Which audio streams to keep (a:N indices). |
| `audio_format` | — | `wav`\|`flac` — full-mix lossless audio (audio kind). |
| `split_channels` | `false` | Split surround into per-group files (audio). |
| `split_format` | `"wav"` | `wav`\|`flac`\|`original` with `split_channels`. |
| `split_groups` | all | Subset of `center,front,surround,lfe`. |
| `channel_subset` | — | One Channels-picker value as one audio file: a group (`front`, `back`, `side`, `center`, `lfe`, `surround`) or a channel (`FL`, `FR`, `FC`, `BL`, …). Implies `split_channels`, overrides `split_groups`; a channel the stream doesn't have is 400. |
| `include_lfe` | `true` | Emit the LFE channel as its own file with `split_channels`. |
| `backend` | `"auto"` | `auto`\|`ffmpeg`\|`mkvmerge`. |
| `remux_first` | `false` | Remux a non-MKV source to a temp MKV first (mkvmerge backend). |
| `embed_subs` | `true` | Mux the sidecar subtitle into a lossless video clip. |
| `burn_subs` | `false` | Burn the subtitles into the picture of a video clip: the lines search reads for the file (`track` picks others), as in the clip's [`cues`](#subtitle-cues). Always re-encodes: `lossless` left out counts as `false`, and `lossless: true` or another `kind` is 400. An audio-only source is cut as audio without them. The job fails when the source has no subtitles. |
| `burn_size`, `burn_position` | `"normal"`, `"bottom"` | How large `burn_subs` draws the lines (`small` \| `normal` \| `large`) and where (`bottom` \| `top`). 400 without `burn_subs`, as is `burn_lines`. |
| `burn_lines` | — | The lines `burn_subs` draws, instead of the source's own: `[{"start": 61.2, "end": 63, "text": "…"}, …]` in seconds of the source, 1 to 20,000 of them. They replace all of them, so send every line the clip should show; those outside the cut are ignored, one with blank text isn't drawn, and a line break in the text is kept. The source needs no subtitles then, and its subtitle file is never changed. |
| `crop` | — | Keep only part of the picture of a video clip or GIF: a ratio `"W:H"` (`"9:16"`, `"1:1"`, `"4:5"`, `"16:9"` or any other; the largest box of that shape), or a rectangle `"X,Y,W,H"`. All numbers of a rectangle and of `crop_at` are percentages of the picture as it is shown, so they mean the same on any resolution. Width and height come out even, pixels square, and `burn_subs` lines are laid out inside the crop. Always re-encodes: `lossless` left out counts as `false`, and for a video clip `lossless: true` is 400. So are `kind: "audio"`, a source with no video (it isn't cut as audio; the reply has `"code": "no_video"` beside `detail`, so a batch can skip it) and a crop that isn't one; the job fails when a side would be under 16 pixels. |
| `crop_at` | `"50,50"` | Where a `crop` ratio sits, `"X,Y"` in percent of the room it leaves: `"0,50"` is the left edge, `"100,50"` the right. Not with a rectangle. |
| `resolution` | `"original"` | `original` \| `1080p` \| `720p`: make the picture of a video clip fit 1920×1080 or 1280×720 (upright for a picture taller than wide), keeping its shape. A picture that fits already is left alone, never enlarged. It comes after `crop`, and `burn_subs` lines are sized for the result. |
| `quality` | `"balanced"` | `compact` \| `balanced` \| `sharp`: how finely the video is encoded. `balanced` is what a clip gets without it, `compact` about half that size, `sharp` about twice. Like `resolution` (other than `original`) it always re-encodes: `lossless` left out counts as `false`, and `lossless: true` or another `kind` is 400 (a GIF is always 480 pixels wide). An audio-only source is cut as audio without them. |
| `default_sub_track` | — | Subtitle track (s:N) to mark as the default in the saved video clip. |
| `chapters` | `true` | Keep chapters (mkvmerge). |
| `template` | default | Output-name template; default `{source}/{timestamp}_{cue}_{folder}`. Tokens, and which come from Jellyfin: [docs/CLI.md](CLI.md#settings). |

## `GET /api/clip/estimate`

About how large `POST /api/clip` makes a **re-encoded video** clip (`lossless: false`) with the
same options. It cuts nothing and reads a few seconds of the source at most.

| Parameter | Default | Notes |
|---|---|---|
| `path` | — | **Required.** A video, or `yt:<video-id>` once it is downloaded (400 before). A source with no video is 400. |
| `start`, `end` | `0`, end of file | The range in seconds. |
| `before`, `after` | `2.0` | Padding around it, 0–60. |
| `audio_tracks` | all | The audio streams kept; repeat it for several. |
| `crop`, `crop_at`, `resolution`, `quality` | — | As in [the clip's body](#post-apiclip-body). |

```json
{"bytes": 3565158, "text": "about 3.4 MB", "seconds": 7.0, "width": 1280, "height": 720}
```

`text` is the number to show (the web app and the CLI do), `width` and `height` the clip's
picture. The encoder aims at a quality, not a size, so this is worked out from the source's own
bitrate at that place and can be off by half or double.

## `POST /api/clip/still` body

Saves the frame a player shows at `at` (the last one that starts at or before it) into the
clips library, at the size it is shown (or a smaller `resolution`), named and described like a clip. It is a job like
any clip, whose one file is the picture.

| Field | Default | Notes |
|---|---|---|
| `path` | — | **Required.** A video, or `yt:<video-id>`. A source with no video (an audio file, an audiobook chapter; cover art doesn't count) is 400. |
| `at` | — | **Required.** Seconds in the source, 0 or more. The job fails when the video ended more than a second before it. |
| `format` | `"png"` | `png` \| `jpeg` (saved as `.jpg`). |
| `burn_subs` | `false` | Draw the subtitle line on screen at `at` into the picture, in the style and from the lines of [a clip's `burn_subs`](#post-apiclip-body). The job fails when no line is on screen then. |
| `burn_size`, `burn_position`, `burn_lines` | `"normal"`, `"bottom"`, — | How large and where that line is, and lines to take it from instead of the source's own, as for [a clip](#post-apiclip-body). |
| `track` | auto | Subtitle track (s:N) for `burn_subs`. |
| `cue_text` | — | Dialogue for the `{cue}` naming token. |
| `crop`, `crop_at` | — | Keep only part of the picture, as [a clip's `crop`](#post-apiclip-body) does. |
| `resolution` | `"original"` | Make the picture fit 1920×1080 or 1280×720, as [a clip's `resolution`](#post-apiclip-body) does. |
| `template` | default | Output-name template, as for a clip. `{timestamp}` and `{end}` are both `at`; a name already taken gets `_2`, `_3`…. |

## Worked example: find a line and cut an audio clip

Assume a token is set (`QC_API_TOKEN=…`) and the site is gated, so we use
`-u api:$TOKEN`. Drop `-u` if the site is open.

```bash
BASE=http://mediabox:8896
FILE="/media/movies/The Terminator (1984)/Terminator.mkv"

# 1. Find the line
curl -s -u "api:$TOKEN" --get "$BASE/api/search" \
     --data-urlencode "path=$FILE" \
     --data-urlencode "query=I'll be back" | jq '.matches[0]'

# 2. Start an audio clip of the best match
JOB=$(curl -s -u "api:$TOKEN" -X POST "$BASE/api/clip" \
     -H 'Content-Type: application/json' \
     -d "{\"path\":\"$FILE\",\"query\":\"I'll be back\",\"match_index\":0,\"kind\":\"audio\"}" \
     | jq -r .job_id)

# 3. Poll until done
until [ "$(curl -s -u "api:$TOKEN" "$BASE/api/jobs/$JOB" | jq -r .status)" = done ]; do sleep 1; done

# 4. Download the result
NAME=$(curl -s -u "api:$TOKEN" "$BASE/api/jobs/$JOB" | jq -r '.files[0].name')
curl -s -u "api:$TOKEN" "$BASE/api/jobs/$JOB/download/$NAME" -o "$NAME"
```

The same in Python (using the `X-API-Key` header instead of basic auth):

```python
import time, requests

BASE = "http://mediabox:8896"
FILE = "/media/movies/The Terminator (1984)/Terminator.mkv"
s = requests.Session()
s.headers["X-API-Key"] = "your-token"      # exempts writes from the CSRF header

hit = s.get(f"{BASE}/api/search", params={"path": FILE, "query": "I'll be back"}).json()
job = s.post(f"{BASE}/api/clip", json={
    "path": FILE, "query": "I'll be back", "match_index": 0, "kind": "audio",
}).json()["job_id"]

while (j := s.get(f"{BASE}/api/jobs/{job}").json())["status"] not in ("done", "failed"):
    time.sleep(1)

name = j["files"][0]["name"]
open(name, "wb").write(s.get(f"{BASE}/api/jobs/{job}/download/{name}").content)
```

> Without a token, a script must send `X-Quipclipper: 1` on every `POST/DELETE`
> (and its basic-auth user/password); the token path exists precisely to avoid
> that. See the deployment env vars in
> [`../web/backend/README.md`](../web/backend/README.md).
