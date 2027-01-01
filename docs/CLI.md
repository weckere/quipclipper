# QuipClipper command reference

Everything the web app can do, the `quipclipper` command can do. Each action in the
web UI is a command here, and the test suite fails if the web app gains an action
that has no command (`web/backend/tests/test_cli_parity.py`). The only exceptions
are playback: streaming video to the browser's player has no meaning on a command
line.

The tables below are generated from the command registry,
`src/quipclipper/commands.py`; edit that file, then regenerate this one with
`python -m quipclipper.commands > docs/CLI.md`. A test fails if this file is stale.

## Two ways to run

**Against a server.** Most commands drive a QuipClipper web server over its HTTP
API, so you can search and clip a library that lives on another machine:

```sh
export QC_URL=https://quipclipper.example.net      # or --server URL
export QC_API_TOKEN_FILE=~/.config/quipclipper/token # or QC_API_TOKEN=...
quipclipper ls /movies
quipclipper search.folder "you're killing me" --path /movies
quipclipper clip "you're killing me" -v "/movies/The Sandlot (1993)/The.Sandlot.mkv" \
    -t audio --out-dir ~/clips
```

Paths are the server's paths. The token is the server's `QC_API_TOKEN`; the CLI
sends it as `X-API-Key` for the app and as basic-auth user `api` for the nginx
password gate in front of it.

**On local files.** `search`, `clip`, `clip.still`, `clip.estimate`, `tracks` and `status`
also work with no server, on files on this machine:

```sh
quipclipper search "i'll be back" --subs movie.srt
quipclipper clip "i'll be back" --video movie.mkv --type audio
```

Which one runs: `--local` wins, then `--server`, then `QC_URL`, then the `server`
setting; with none of them, commands run locally, and commands that need a server
exit with code 3.

## Names, output and scripting

- Commands are named `<area>.<action>` (`bookmark.add`). The common ones also have
  a short name: `status`, `ls`, `tracks`, `search`, `clip`, `jobs`.
  `quipclipper commands` lists them all; `quipclipper help <command>` shows one.
- Output is readable text. Add `--json` (before the command name) for one line of
  JSON, the same shape the HTTP API returns. Errors in JSON mode are
  `{"error": {"code": ..., "message": ...}}`.
- Jobs (clips, YouTube adds and downloads, subtitle backfills) are followed until
  they finish (`index.library` returns at once unless `--wait`: a library run takes
  hours); `--no-wait` returns the job id at once, and `--out-dir DIR`
  downloads the finished files. Ctrl-C cancels a job you're waiting on (a clip cut
  that has started can't stop: it finishes on the server), and stops a batch.
- `--safe` refuses every command marked ⚠ (it changes or deletes data). Use it for
  agents.
- Batch commands read the `--json` output of another command on stdin, the way the
  web app's "selected" bars work:

  ```sh
  quipclipper --json search.folder "baby" --path /movies \
    | quipclipper --json clip.batch --kind audio --out-dir ~/clips
  ```

- `quipclipper run script.jsonl` runs one command per line,
  `{"command": "bookmark.add", "params": {...}}`, and prints one JSON result per line.

## Checking for updates

`quipclipper update.check` asks GitHub for the latest release and says whether it is
newer than this build, and how to update this kind of install (Docker, NixOS, Nix or
pip). It never updates anything. Against a server it checks for the server (the web
app's Settings ▸ Updates); with no server, for this install of the CLI, keeping the
answer in `~/.cache/quipclipper/update.json` for `update.status`. A server also checks
once a day unless that is turned off (`update.settings --no-daily`, or
`QC_UPDATE_CHECK=0`: see [DEPLOY.md](DEPLOY.md#checking-for-updates)).

A build from `dev` reads `dev build 2da1479, ahead of 0.5.1`: its commit, and the
release it is based on. An update is available only when a release newer than that is
out.

## Settings

`quipclipper settings.set <key> <value>` stores defaults in
`~/.config/quipclipper/cli.json`. They are the CLI's version of the web app's
per-browser preferences.

| Setting | Meaning |
|---|---|
| `server` | Server URL when `--server` and `QC_URL` aren't set. |
| `token_file` | File holding the API token. |
| `clip_template` | Default `--template` (the web app's Name box). |
| `sub_langs` | Default subtitle languages (the web app's Subtitle languages setting). |
| `out_dir` | Default `--out-dir` for finished jobs. |

Clip name templates use these tokens; `/` makes subfolders, and a token with no value
is dropped along with the separators around it.

| Token | Value |
|---|---|
| `{timestamp}`, `{end}` | The clip's start and end, as `HH-MM-SS` |
| `{duration}` | Its length in whole seconds |
| `{cue}` | The line of dialogue (first 80 characters) |
| `{title}` | The episode's or movie's title from Jellyfin; else the folder name |
| `{show}` | The series from Jellyfin (a movie's title for a movie); else the folder name |
| `{season}`, `{episode}` | Two digits, from Jellyfin; else from an `S03E26` in the file name |
| `{year}` | The production year from Jellyfin; else a year in the file name |
| `{folder}` | The folder name: the show folder past a `Season N` folder, or the movie's |
| `{source}` | The source file's name without its extension |
| `{date}` | Today, as `YYYY-MM-DD` |

The Jellyfin values need Jellyfin on the server (`jellyfin.lookup PATH` shows what it
knows about a file); a file Jellyfin doesn't know, and a local-mode cut, use the
parsed values. The server's default is `{source}/{timestamp}_{cue}_{folder}`. The
earlier default `{source}/{timestamp}_{cue}_{title}` is read as it, so clips named
by default land where they always did.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | Failed: a server error, a failed job, no matches, or `update.check` couldn't reach GitHub |
| 2 | Usage error, or the server rejected the request as invalid |
| 3 | No server configured, the server can't be reached, or it redirects (use the URL it redirects to) |
| 4 | The server refused the token |
| 5 | Refused by `--safe` |

# Commands

## server

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `server.health` (`status`) | Show the version and which media tools are installed. |  | `GET /api/health` · local | Status line at the foot of every page |
| `server.config` | Show the server's configuration (media roots, limits, subtitle languages). |  | `GET /api/config` | Loaded on start |

## update

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `update.status` | Show this build (a release, or a dev build and the release it is based on), what the last check for updates found, the daily check's setting and how to update this install. |  | `GET /api/update` · local | Settings ▸ Updates, and the notice by the version at the foot of every page |
| `update.check` | Check for updates now: ask GitHub for the latest release and say whether it is newer than this build (only the request is sent, naming the version). It never updates anything. |  | `POST /api/update/check` · local | Check for updates (Settings ▸ Updates) |
| `update.settings` | Turn the server's daily check for updates on or off, for every browser. Once set, this wins over QC_UPDATE_CHECK. | `--daily` | `PUT /api/update/settings` | Check once a day (Settings ▸ Updates) |

## transcribe

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `transcribe.file` ² | Transcribe one audio file with whisper.cpp: its lines with word timings, in seconds inside the file. A server is sent the file and keeps nothing (a job at idle priority, queued behind other transcriptions; its caps are in server.health); run here, it is heard on this machine. | `FILE` `--lang` `--model` `--wait` | `POST /api/transcribe` · local | — |

## library

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `library.roots` | List the media roots. |  | `GET /api/library/roots` | Library home |
| `library.browse` (`ls`) | List a folder (no path: the media roots; 'yt:': YouTube items; an EPUB: its chapters). | `PATH` | `GET /api/library/browse` | Folder rows, breadcrumbs, Back |
| `library.find` | Find files and folders by name. | `QUERY` `--path` `--limit` | `GET /api/library/search` | Library filter box |

## youtube

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `youtube.add` | Add a YouTube video by URL (fetches its transcript, not the video). | `URL` `--wait` `--out-dir` | `POST /api/youtube` | YouTube Add button |
| `youtube.remove` ⚠ | Remove a YouTube item (and any downloaded copy). | `VIDEO_ID` | `DELETE /api/youtube/{video_id}` | YouTube row ✕ |
| `youtube.download` | Download a YouTube item's full video to the server. | `VIDEO_ID` `--wait` `--out-dir` | `POST /api/youtube/{video_id}/download` | ⬇ Download video |
| `youtube.delete-download` ⚠ | Delete a YouTube item's downloaded video (the item stays). | `VIDEO_ID` | `DELETE /api/youtube/{video_id}/download` | 💾 Remove download |

## item

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `item.info` (`tracks`) | Show a file's streams, duration and subtitle tracks. | `PATH` `--langs` | `GET /api/items` · local | Opening an item (Open in workspace, also on a search hit); stream selector |
| `item.script` | Print a file's subtitle script (every cue with its times). | `PATH` `--track` `--offset` `--fmt` `--machine²` | `GET /api/items/subtitles` | Script view; subtitle track picker |
| `item.reindex` | Re-read a file's subtitles (or re-fetch a YouTube transcript), clearing its cache. | `PATH` | `POST /api/items/subtitles/reindex` | ↻ Reindex subtitles (item) |
| `item.fetch-subs` | Fetch subtitles from YouTube for one library video. | `PATH` `--wait` `--out-dir` | `POST /api/media/fetch-subs` | ⬇ Fetch subtitles from YouTube (item) |
| `item.fetch-metadata` | Fetch a library video's missing YouTube metadata: thumbnail, .info.json, description and .nfo (the video isn't downloaded again; existing files stay). | `PATH` `--wait` `--out-dir` | `POST /api/media/fetch-metadata` | ⬇ Fetch metadata from YouTube (item) |
| `item.link` | A link that opens a file in the web app at a moment, with a range selected (needs QC_PUBLIC_URL on the server). | `PATH` `--at` `--sel` `--track` | `GET /api/items/link` | Copy link (workspace selection; search hit) |
| `item.peaks` | Waveform peaks of a span: min/max pairs as base64 int16 (raw samples when zoomed past one per bin). Long spans come from a cached overview built in the background (202 while it builds). | `PATH` `--start` `--end` `--bins` `--audio` `--chan` `--keyframes` | `GET /api/items/peaks` | Waveform strip (workspace): drawing, zoom and pan |
| `item.listen` | Hear a moment of a file: a small audio-only excerpt (mono AAC) of START..END, saved as a file, or played here with --play. The web app's search results play it in place (M26). | `PATH` `--start` `--end` `--audio` `--out-dir` `--play` | `GET /api/media/audio` | Listen button on each search result row |
| `item.snap` | The nearest zero crossing or quiet point to a time: where to put a cut so it starts without a click. | `PATH` `--t` `--mode` `--radius` `--db` `--audio` `--chan` | `GET /api/items/snap` | Waveform strip: Snap to zero crossing / silence while dragging a handle |
| `item.transcribe` ² | Transcribe a file's audio with whisper.cpp, for lines the subtitles leave out: a range (--start/--end), every gap between subtitle lines, or the whole file. Runs as a background job at idle priority; lines it hears are searchable and marked as machine-made. | `PATH` `--mode` `--start` `--end` `--model` `--audio` `--redo` `--wait` `--out-dir` | `POST /api/items/transcribe` · local | Transcribe selection (waveform); Fill gaps / Transcribe file (Machine transcript bar) |
| `item.transcript` ² | Show a file's machine transcript: the lines whisper heard, with what was transcribed. | `PATH` `--fmt` `--lines` `--source` | `GET /api/items/transcript` · local | Machine transcript bar (workspace) |
| `item.transcript-clear` ² ⚠ | Delete a file's machine transcript (not a copy in the library). | `PATH` | `DELETE /api/items/transcript` · local | Machine transcript bar: Delete transcript |
| `item.transcript-copy` ² ⚠ | Copy a file's machine transcript into the library as a subtitle sidecar, <name>.<lang>.whisper.srt, next to the file (writable folders only). From then on it also shows in the player's captions and in Jellyfin. | `PATH` | `POST /api/items/transcript/library` · local | Machine transcript bar: Copy to library |
| `item.transcript-uncopy` ² ⚠ | Remove the machine transcript sidecar (…whisper.srt) from the library; the transcript itself stays. | `PATH` | `DELETE /api/items/transcript/library` · local | Machine transcript bar: Remove from library |

## search

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `search.item` (`search`) | Search one file's dialogue. | `QUERY` `--path` `--track` `--limit` `--min-score` `--max-span` `--machine²` `--subs¹` `--langs¹` | `GET /api/search` · local | Top-bar search, scope This video |
| `search.folder` | Search dialogue across every file in one or more folders. | `QUERY` `--path` `--limit` `--min-score` `--max-span` `--machine²` | `GET /api/search/folder` | Top-bar search, scope This folder / Whole library |

## index

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `index.status` | Show how many files in a folder have cached subtitles. | `PATH` | `GET /api/search/folder/index-status` | Dialogue index card |
| `index.lines` | Show the line index: how many cached subtitle files a library-wide line search can narrow down by word, and how far filling it in for files cached before it existed has got (it starts with the server). |  | `GET /api/search/line-index` |  |
| `index.build` | Cache the subtitles of every file in a folder (prints progress). | `PATH` `--force` | `POST /api/search/folder/index` | Index N files; Re-index all (Dialogue index card) |
| `index.library` | Index every file under the library roots (or one folder of any size) that isn't indexed yet, as a background job: one file at a time at idle priority, cancellable, and a rerun resumes where the last one stopped (files indexed, or known to have no subtitles, are skipped). Only ever on request. | `PATH` `--wait` | `POST /api/search/library/index` | Index the whole library (Dialogue index card, library root); Index N files in the background (a folder over 500 files); ✕ Cancel |
| `index.library-status` | Show the library index job: the one running, and how far the last run got (kept across restarts). |  | `GET /api/search/library/index` | Dialogue index card (library root) |
| `index.library-failures` | List every file the last library index run (or the one running) failed on, with its reason: grouped by reason and counted, the most common first (kept across restarts). |  | `GET /api/search/library/index/failures` | Failed files (Dialogue index card, library root) |
| `index.file` | Re-index files whose subtitles changed (what the Bazarr, Sonarr and Radarr hooks call): media or subtitle files, in the caller's own paths (the server's QC_PATH_MAP maps them). Queued, each once, and re-indexed by one job at idle priority; a file already current is left alone. | `PATH` `--force` | `POST /api/index/file` | Re-index them (the changed-subtitles banner in a folder and in search results) |
| `index.file-status` | Show the re-index hooks' queue: the job draining it, the files waiting, and the last results. |  | `GET /api/index/file` | — |
| `index.changes` | Show the files whose subtitles changed since they were indexed, as the hourly timestamp-only check (and the folders viewed since) found them. It only checks: nothing is re-indexed until you ask. |  | `GET /api/index/changes` | Index out of date: N files (library home) |
| `index.reindex-changed` | Re-index every file `index.changes` lists, in the background at idle priority, one at a time. |  | `POST /api/index/changes/reindex` | Re-index them (the Index out of date badge) |
| `index.fetch-subs` | Fetch missing YouTube subtitles for every video in a folder. | `PATH` `--wait` `--out-dir` | `POST /api/search/folder/fetch-subs` | ⬇ Fetch missing YouTube subtitles; ✕ Cancel |
| `index.fetch-metadata` | Fetch missing YouTube metadata (thumbnail, .info.json, description, .nfo) for every video in a folder. | `PATH` `--wait` `--out-dir` | `POST /api/search/folder/fetch-metadata` | ⬇ Fetch missing YouTube metadata; ✕ Cancel |
| `index.transcribe` ² | Transcribe a folder's files with whisper.cpp, one after another at idle priority: whole files that have no subtitles (audio without a transcript included), or the gaps between every file's subtitle lines. Only ever on request; cancel it like any job. | `PATH` `--mode` `--model` `--wait` `--out-dir` | `POST /api/search/folder/transcribe` | Transcribe files without subtitles; Fill gaps in every file (Dialogue index card); ✕ Cancel |
| `index.transcript-orphans` ² | List the stored machine transcripts no file needs any more: their media file was deleted (with --stale, also replaced since), or they can't be read. Deletes nothing. | `--stale` | `GET /api/transcripts/orphans` · local | Library home: the orphaned transcripts count |
| `index.transcript-clean` ² ⚠ | Delete the stored machine transcripts `index.transcript-orphans` lists. Never runs on its own; copies in the library stay. A disk that isn't mounted counts as nothing deleted. | `--stale` | `POST /api/transcripts/clean` · local | Library home: Remove orphaned transcripts |

## clip

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `clip.create` (`clip`) | Cut a clip: around a line of dialogue (QUERY) or between --start and --end. | `QUERY` `--path` `--start` `--end` `--match-index` `--min-score` `--max-span` `--track` `--cue-text` `--before` `--after` `--kind` `--lossless` `--audio-format` `--audio-tracks` `--backend` `--chapters` `--remux-first` `--embed-subs` `--burn-subs` `--burn-size` `--burn-position` `--crop` `--crop-at` `--resolution` `--quality` `--split-channels` `--split-format` `--split-groups` `--channel-subset` `--include-lfe` `--template` `--default-sub-track` `--burn-lines` `--wait` `--out-dir` `--subs¹` `--langs¹` `--pick¹` `--limit¹` `--out¹` `--yes¹` `--hwaccel¹` `--vaapi-device¹` | `POST /api/clip` · local | ✂ Make clip (with its options); ✂ on a search hit |
| `clip.batch` | Cut one clip per JSON line on stdin: search hits, bookmarks or clips-library entries (pipe from search.folder, bookmark.list or clips.list with --json). With --crop, a row with no video is skipped. | `--path` `--kind` `--lossless` `--audio-format` `--audio-tracks` `--backend` `--chapters` `--remux-first` `--embed-subs` `--burn-subs` `--burn-size` `--burn-position` `--crop` `--crop-at` `--resolution` `--quality` `--split-channels` `--split-format` `--split-groups` `--channel-subset` `--include-lfe` `--template` `--default-sub-track` `--wait` `--out-dir` | (client) | Clip selected / Export selected (search, bookmarks, clips) |
| `clip.nowplaying` | Clip the line just heard on a Jellyfin client: the cue at or before its playhead (less --back seconds), cut like clip.create. Needs Jellyfin on the server. | `--session` `--back` `--lines` `--before` `--after` `--kind` `--lossless` `--audio-format` `--audio-tracks` `--backend` `--chapters` `--remux-first` `--embed-subs` `--burn-subs` `--burn-size` `--burn-position` `--crop` `--crop-at` `--resolution` `--quality` `--split-channels` `--split-format` `--split-groups` `--channel-subset` `--include-lfe` `--template` `--default-sub-track` `--wait` `--out-dir` | (client) | Now playing card and scope: open at the playhead, then ✂ Make clip |
| `clip.still` | Save one frame of a video as a picture, at full size, filed like a clip: the frame a player shows at --at. | `PATH` `--at` `--format` `--burn-subs` `--burn-size` `--burn-position` `--burn-lines` `--track` `--cue-text` `--crop` `--crop-at` `--resolution` `--template` `--wait` `--out-dir` `--subs¹` `--out¹` | `POST /api/clip/still` · local | Save frame (Selection panel), with Burn in subtitles (its Size, Position and edited lines), Crop, Resolution and Frame format |
| `clip.estimate` | About how large a re-encoded video clip will be, before cutting it: the options that change its size, as clip.create takes them. Worked out from the source's own bitrate there; the clip can be half that size or twice it. | `PATH` `--start` `--end` `--before` `--after` `--audio-tracks` `--crop` `--crop-at` `--resolution` `--quality` | `GET /api/clip/estimate` · local | The size beside Quality in the clip options |

## jellyfin

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `jellyfin.sessions` (`nowplaying`) | What each Jellyfin client is playing: device, title, playhead and the file in the library, and whether jellyfin.play can start something on it. | `--all` | `GET /api/jellyfin/sessions` | Now playing card (library) and scope (search box); the device list of Play on… |
| `jellyfin.play` | Play a library file on a Jellyfin client (a TV app, Jellyfin in a browser), starting at a time: e.g. a little before a line found here. A client already playing that file seeks there. Infuse can't be controlled. | `PATH` `--session` `--at` `--subtitles` `--track` | `POST /api/jellyfin/play` | Play on… (a search hit, a match in the workspace, the workspace selection) |
| `jellyfin.lookup` | What Jellyfin knows about a library file or folder: its title, series, season, episode, year, ids and artwork, and the values its clip names get. | `PATH` | `GET /api/jellyfin/lookup` | Posters and titles on library rows, the workspace header and Now playing |
| `jellyfin.reindex` | Rebuild the path index from Jellyfin now (it is rebuilt hourly on its own), e.g. after adding media. |  | `POST /api/jellyfin/index` | — |

## play

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `play.targets` | List the play targets: paired apps (a TV remote app) waiting for lines to play, e.g. in VLC. |  | `GET /api/play/targets` | The paired TV apps in Play on… |
| `play.send` | Play a library file on a play target from a time. Waits up to 10 s for the target to take it (409 when it isn't listening) and reports what it did. | `PATH` `--target-id` `--at` `--subtitles` `--track` | `POST /api/play/targets/{target_id}` | Play on… (a paired TV app in the list) |

## media

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `media.link` | A short-lived signed link (6 h) to a library file that a player such as VLC opens with no token, Range requests and all, and one to its subtitles as SRT or WebVTT; with --start, a playlist that starts there. A paired app needs the media.link scope. | `PATH` `--subtitles` `--track` `--subtitles-format` `--start` | `GET /api/media/link` | — |

## job

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `job.list` (`jobs`) | List jobs of every kind: all queued and running ones, then the 20 that ended last. | `--active` | `GET /api/jobs` | Jobs popover |
| `job.get` | Show one job. | `JOB_ID` | `GET /api/jobs/{job_id}` | Job progress polling |
| `job.wait` | Wait for a job to finish. | `JOB_ID` `--out-dir` | (client) | Job progress polling |
| `job.cancel` ⚠ | Cancel a queued or running job, or forget a finished one. | `JOB_ID` | `DELETE /api/jobs/{job_id}` | Cancel / Dismiss in the Jobs popover; ✕ Cancel (folder subtitle fetch) |
| `job.download` | Download a finished job's file (all files if FILENAME is omitted). | `JOB_ID` `FILENAME` `--out-dir` | `GET /api/jobs/{job_id}/download/{filename}` | ⤓ link after a clip finishes |

## bookmark

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `bookmark.list` | List bookmarks (all, or one file's). | `--path` | `GET /api/bookmarks` | Bookmarks view; item bookmark list |
| `bookmark.add` | Save a range as a bookmark. | `PATH` `--start` `--end` `--label` `--before` `--after` `--sub-track` `--audio-track` `--channel-subset` `--cue` | `POST /api/bookmarks` | ★ Save bookmark; ★ on a search hit |
| `bookmark.update` ⚠ | Rename a bookmark or change its padding. | `BOOKMARK_ID` `--label` `--before` `--after` | `PATCH /api/bookmarks/{bookmark_id}` | Bookmark −/+ buffer |
| `bookmark.delete` ⚠ | Delete a bookmark. | `BOOKMARK_ID` | `DELETE /api/bookmarks/{bookmark_id}` | Bookmark ✕ |
| `bookmark.clear` ⚠ | Delete every bookmark. |  | `DELETE /api/bookmarks` | Clear all |
| `bookmark.batch` | Bookmark one search hit per JSON line on stdin (pipe from search.folder --json). | `--path` | (client) | Bookmark selected |

## clips

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `clips.list` | List finished clips and LeadStinger set files (a folder of the clips library, or everything under it), each with its metadata: source, line, show and episode, codec, channels, duration. | `FOLDER` `--recursive` `--q` `--kind` `--since` `--sort` | `GET /api/clips` | Clips view |
| `clips.download` | Download a clip or set file from the clips library. | `CLIP_PATH` `--as` `--out-dir` | `GET /api/clips/download/{clip_path}` | Clip Download link |
| `clips.backfill` ⚠ | Give clips cut before metadata sidecars existed a best-effort one (ffprobe, the file name, Jellyfin); re-attach moved clips' sidecars and drop those of deleted clips. Safe to run again. | `--wait` `--out-dir` | `POST /api/clips/backfill` | — |

## leadstinger

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `leadstinger.set` | Make a LeadStinger set file (.lsset) from JSON lines on stdin: search hits, bookmarks or clips-library entries, each cut as FLAC with its padding and trimmed to its line. When the server can name its address, it then opens the set's leadstinger://quip link, so LeadStinger imports it as tiles. | `NAME` `--before` `--after` `--path` `--hosted` `--wait` `--out-dir` `--open` | `POST /api/leadstinger/set` | Send to LeadStinger button beside Make clip (when the server can't name its own address), the toggle beside Clip / Export selected, or the Send to LeadStinger button on a search result row (no address: a one-tile set) |
| `leadstinger.send` | Put the clips on stdin straight into LeadStinger on this machine: a new set, or appended to an existing one with --set. | `NAME` `--set` `--before` `--after` `--path` `--leadstinger-cli` `--data-dir` | (client) | — |
| `leadstinger.quip` | Send one line to LeadStinger: cut it as FLAC with its padding into the clips library (LeadStinger/) and open its leadstinger://quip link, so LeadStinger downloads it into a tile trimmed to the line. The link names QC_PUBLIC_URL, else the advertised URL, else the address this CLI reached the server at. | `PATH` `--start` `--end` `--title` `--before` `--after` `--set` `--track` `--open` | `POST /api/leadstinger/quip` | Send to LeadStinger button beside Make clip, the toggle with Clip / Export selected on one line, or the Send to LeadStinger button on a search result row |
| `leadstinger.link` | The leadstinger://quip link for a clip already in the clips library, opened here so LeadStinger downloads it into a new tile (a set file, .lsset: its tiles, as a set; no --title, --start, --end or --set). The server it names is chosen as for leadstinger.quip. | `CLIP` `--title` `--start` `--end` `--set` `--open` | `GET /api/leadstinger/link` | Send to LeadStinger on a clip or set row (Clips library), or the toggle with Export selected on one clip |
| `leadstinger.connect` | Open LeadStinger's Connect prompt for this server (a leadstinger://pair link): LeadStinger asks to connect, then pairs, so nobody pastes a token. The server is QC_PUBLIC_URL, else the advertised URL, else the address this CLI reached it at. | `--open` | (client) | Connect LeadStinger (Settings ▸ Connected apps) |

## sets

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `sets.list` | List the hosted LeadStinger sets: id, name, revision, when each was made and last changed, its tiles and bytes. |  | `GET /api/sets` | Sets (main navigation) |
| `sets.get` | Show one hosted set: its summary, its LeadStinger manifest (one set; tiles name their clips as media/SHA256.EXT) and its media files. | `SET_ID` | `GET /api/sets/{set_id}` | Sets ▸ a set (opens the set editor) |
| `sets.media` | Download one of a hosted set's clips or pictures by its name (SHA256.EXT, as the manifest names it) or its bare hash. | `SET_ID` `MEDIA_NAME` `--out-dir` | `GET /api/sets/{set_id}/media/{media_name}` | Set editor ▸ Play (audition a pad) |
| `sets.download` | Download a hosted set as a LeadStinger set file (.lsset), its clips named after their tiles, for LeadStinger's File > Import Set. | `SET_ID` `--linked` `--out-dir` | `GET /api/sets/{set_id}/lsset` | Sets ▸ Download, With linked sets |
| `sets.new` | Make a new, empty hosted set for the web editor (or sets.edit) to fill (a taken name gets a number). | `NAME` `--columns` | `POST /api/sets/new` | Sets ▸ New set |
| `sets.upload` | Upload a LeadStinger set file (.lsset or a zipped pack folder): each set in it becomes a new hosted set (a taken name gets a number). | `FILE` `--name` | `POST /api/sets` | Sets ▸ Upload set file |
| `sets.replace` ⚠ | Replace a hosted set with the one set in a set file. Refused (409, with the set's revision) unless --base-revision is its revision now. | `SET_ID` `FILE` `--base-revision` | `PUT /api/sets/{set_id}` | — |
| `sets.manifest` ⚠ | Replace a hosted set's manifest with a JSON file (what sets.get shows as manifest, edited). It may name only media the set has (sets.add-media first); media it no longer names are removed. 409 when --base-revision is stale. | `SET_ID` `FILE` `--base-revision` | `PUT /api/sets/{set_id}/manifest` | Set editor ▸ Save |
| `sets.edit` ⚠ | Change a hosted set as the web editor does: arrange its pads (move, blank, unblank, remove), set a pad's title, emoji, colour, trim, volume, gain, fades, loop, press options, vamp, markers, picture and subtitles, what an action pad does and its targets (also pads of other hosted sets), add a pad or give one a new clip, rename it. Reads the set, applies each --op in order and writes the whole manifest back (409 when it changed since). Every field it doesn't change is kept. Operations: move TILE slot|gap ROW:SLOT, move TILE row ROW, blank ROW:SLOT, unblank ROW:SLOT, remove TILE, set TILE FIELD=VALUE, marker TILE add SECONDS [NAME], marker TILE set N at=SECONDS|name=NAME, marker TILE remove N, subtitle TILE add START[,END] TEXT, subtitle TILE set N text=TEXT|start=SECONDS|end=SECONDS|at=SECONDS, subtitle TILE remove N, subtitle TILE clear, action TILE kind=play|fade|stop|pause|play_on, action TILE fade=SECONDS, action TILE off, target TILE add PAD|all|SET_ID:PAD|SET_ID [OFFSET], target TILE set N offset=SECONDS, target TILE move N PLACE, target TILE remove N, add media/SHA.EXT [TITLE], add action KIND [TITLE], file TILE media/SHA.EXT, name NAME (from 0; docs/MANUAL.md, Sets). | `SET_ID` `--op` `--base-revision` `--dry-run` | (client) | Set editor: drag or Ctrl+arrow a pad, blanks, the inspector (Save writes them) |
| `sets.add-media` | Add a clip or picture to a hosted set's media, for the next sets.manifest to name (the reply gives its media/SHA256.EXT). The revision doesn't change. | `SET_ID` `FILE` `--ext` | `POST /api/sets/{set_id}/media` | Set editor ▸ Add pads / Replace clip / Add picture |
| `sets.add-tile` | Add a tile playing an audio file at the end of a hosted set. | `SET_ID` `FILE` `--title` `--ext` `--base-revision` | `POST /api/sets/{set_id}/tiles` | — |
| `sets.replace-file` ⚠ | Give one tile of a hosted set a new audio file, keeping every other setting of the tile. | `SET_ID` `TILE` `FILE` `--ext` `--base-revision` | `PUT /api/sets/{set_id}/tiles/{tile}/file` | — |
| `sets.tile-id` | Show the id an action in another hosted set names a tile by (hosted_id), giving the tile one if it has none. sets.edit's target SET_ID:PAD does this itself. The set's revision doesn't change. | `SET_ID` `TILE` `--base-revision` | `POST /api/sets/{set_id}/tiles/{tile}/id` | Set editor ▸ Action ▸ Add target (a pad of another set) |
| `sets.rename` | Rename a hosted set (a taken name gets a number). | `SET_ID` `NAME` `--base-revision` | `POST /api/sets/{set_id}/rename` | Sets ▸ Rename |
| `sets.duplicate` | Copy a hosted set into a new one (named NAME 2 unless --name says otherwise). | `SET_ID` `--name` | `POST /api/sets/{set_id}/duplicate` | Sets ▸ Duplicate |
| `sets.delete` ⚠ | Delete a hosted set and its media. | `SET_ID` `--base-revision` | `DELETE /api/sets/{set_id}` | Sets ▸ Delete |

## pair

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `pair.list` | List the apps waiting for access (pairing requests): their name, host, code, who asked (address, tailnet user), expiry, and the scopes they ask for (none: full access). |  | `GET /api/pair` | The pairing banner on every page |
| `pair.approve` ⚠ | Let an app in: approve its pairing request. Check first that the code is the one the app shows. Its next poll collects its own client token. | `PAIR_ID` | `POST /api/pair/{pair_id}/approve` | Allow on the pairing banner |
| `pair.deny` ⚠ | Turn down an app's pairing request. | `PAIR_ID` | `POST /api/pair/{pair_id}/deny` | Deny on the pairing banner |

## clients

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `clients.list` | List the connected apps: name, host, what each may do (its scopes, or full access), who paired them (address, tailnet user), when they paired and when they were last used. |  | `GET /api/clients` | Settings ▸ Connected apps |
| `clients.revoke` ⚠ | Disconnect an app: revoke its client token. 'self' revokes the client token this CLI is using. | `CLIENT_ID` | `DELETE /api/clients/{client_id}` | Revoke (Settings ▸ Connected apps) |

## settings

| Command | What it does | Arguments | API | Web UI |
|---|---|---|---|---|
| `settings.list` | Show the CLI settings. |  | (client) | — |
| `settings.get` | Show one CLI setting. | `KEY` | (client) | — |
| `settings.set` ⚠ | Change a CLI setting (empty value clears it). | `KEY` `VALUE` | (client) | Name field (clip bar); Subtitle languages (Settings) |

⚠ destructive: refused with `--safe`. ¹ local mode only. ² machine transcription: only where whisper-cli and a model are installed, see [TRANSCRIPTION.md](TRANSCRIPTION.md).
