"""The command registry: every action the web UI offers, as a CLI command.

One plain-data table drives the CLI (``quipclipper <id>``), the generated
reference ``docs/CLI.md`` and the parity tests in ``web/backend/tests``. The
tests fail when the web app gains a route or the frontend gains an API call
that no command here covers, so a new UI action has to be added here first.

No web framework is imported, so the CLI package stays free of FastAPI.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from quipclipper.burn import BURN_POSITIONS, BURN_SIZES
from quipclipper.encode import QUALITIES, RESOLUTIONS

# Where a parameter goes on the wire. FILE: a local file whose bytes are the request body.
PATH, QUERY, BODY, CLIENT, FILE = "path", "query", "body", "client", "file"


@dataclass(frozen=True)
class Param:
    """One command parameter.

    ``name`` is the wire name (the API's query/body/path field). The CLI flag is
    ``--name`` with underscores as hyphens, plus ``flags``; ``main`` makes it the
    positional argument. ``where="client"`` parameters never reach the server.
    ``local_only`` ones are accepted only when the command runs locally.
    """

    name: str
    type: str  # str | int | float | bool | list[str] | list[int] | lines (a file of them)
    help: str
    where: str = QUERY
    required: bool = False
    default: Any = None
    main: bool = False
    flags: tuple[str, ...] = ()
    choices: tuple[str, ...] | None = None
    local_only: bool = False
    # bool params only: the "--x/--no-x" pair, when the off form isn't "--no-<name>".
    negative: str | None = None
    # Part of machine transcription (M21): left out of the CLI's help while transcription is
    # off there (no whisper-cli and model, or QC_TRANSCRIBE=0; D-053), marked in docs/CLI.md.
    transcription: bool = False


@dataclass(frozen=True)
class Command:
    """One CLI command and the API endpoint it drives.

    mode:
      server  needs a quipclipper server (``--server`` / ``QC_URL``)
      local   runs on this machine only
      both    calls the server when one is configured, else runs locally
      client  CLI-side composition of other commands (batch, wait, settings)
    response:
      json    print the JSON reply
      job     the reply is ``{job_id}``; follow it with ``--wait``
      lines   stream text lines as they arrive
      file    save the reply body to a file

    ``transcription`` commands (machine transcription, M21) are hidden from the CLI's
    help and ``commands``, and refused locally, while transcription is off there (no
    whisper-cli and model, or QC_TRANSCRIBE=0; D-053); a server with it off answers them
    404. docs/CLI.md lists them with a marker.
    """

    id: str
    summary: str
    method: str | None
    path: str | None
    params: tuple[Param, ...] = ()
    mode: str = "server"
    response: str = "json"
    destructive: bool = False
    shortcut: str | None = None
    ui: str = ""
    transcription: bool = False
    area: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "area", self.id.split(".", 1)[0])

    @property
    def main_param(self) -> Param | None:
        return next((p for p in self.params if p.main), None)


# --- shared parameter sets ------------------------------------------------

_SEARCH_TUNING = (
    Param("min_score", "float", "Drop matches scoring below this (0-100; 100 is the words "
          "verbatim, 75 and under the words in any order).", default=60.0),
    Param("max_span", "int", "Most consecutive captions one match may join.", default=3),
)

# Lines edited for one export (clip.create and clip.still): they belong to one file.
_BURN_LINES = Param("burn_lines", "lines", "With --burn-subs, draw the lines in this file "
                    "instead of the source's own: a subtitle file (SRT, VTT, ASS), or JSON, "
                    "[{\"start\": 61.2, \"end\": 63, \"text\": \"...\"}, ...], timed as the "
                    "source is. `quipclipper --json item.script FILE` prints one to edit.", where=BODY)

# Clip options shared by clip.create and clip.batch (ClipRequest fields).
_CLIP_OPTIONS = (
    Param("kind", "str", "Clip type.", where=BODY, default="video",
          choices=("audio", "video", "gif"), flags=("--type", "-t")),
    Param("lossless", "bool", "Stream-copy instead of re-encoding. Default: re-encode "
          "video (frame-exact), copy audio.", where=BODY),
    Param("audio_format", "str", "Full-mix lossless audio: one file keeping every "
          "channel. Audio clips only.", where=BODY, choices=("wav", "flac")),
    Param("audio_tracks", "list[int]", "Audio stream(s) to keep, by a:N index, "
          "comma-separated (e.g. 0,2). Default: all.", where=BODY,
          flags=("--audio-track", "-A")),
    Param("backend", "str", "Cutting backend; auto uses mkvmerge for lossless MKV cuts.",
          where=BODY, default="auto", choices=("auto", "ffmpeg", "mkvmerge")),
    Param("chapters", "bool", "Keep chapters in mkvmerge output.", where=BODY, default=True),
    Param("remux_first", "bool", "Remux the source to a temporary MKV before cutting.",
          where=BODY, default=False),
    Param("embed_subs", "bool", "Mux the subtitle file into video clips.", where=BODY,
          default=True),
    Param("burn_subs", "bool", "Burn the subtitles into the picture of a video clip, so they "
          "show everywhere: the lines search reads (--track picks others). Always re-encodes.",
          where=BODY, default=False),
    Param("burn_size", "str", "How large --burn-subs draws the lines. Default: normal.",
          where=BODY, choices=tuple(BURN_SIZES)),
    Param("burn_position", "str", "Where --burn-subs draws the lines. Default: bottom.",
          where=BODY, choices=tuple(BURN_POSITIONS)),
    Param("crop", "str", "Crop the picture of a video clip or GIF: a ratio (9:16, 1:1, 4:5, "
          "16:9 or any W:H), or a rectangle X,Y,W,H in percent of the picture. Always "
          "re-encodes; a source with no video is refused.", where=BODY),
    Param("crop_at", "str", "Where a --crop ratio sits, as X,Y in percent of the room it "
          "leaves: 0,50 is the left edge, 100,50 the right. Default: 50,50, the middle.",
          where=BODY),
    Param("resolution", "str", "Make the picture of a re-encoded video clip fit 1920x1080 or "
          "1280x720 (upright for a tall one); a smaller one is never enlarged. Default: "
          "original.", where=BODY, choices=tuple(RESOLUTIONS)),
    Param("quality", "str", "How finely a video clip is re-encoded: compact is about half "
          "the size of balanced, sharp about twice. Default: balanced. clip.estimate says "
          "about how large it will be.", where=BODY, choices=tuple(QUALITIES)),
    Param("split_channels", "bool", "Split a surround track into per-group files.",
          where=BODY, default=False),
    Param("split_format", "str", "Format for --split-channels.", where=BODY, default="wav",
          choices=("wav", "flac", "original")),
    Param("split_groups", "list[str]", "Channel groups to export when splitting, "
          "comma-separated subset of front,center,surround,lfe. Default: all.",
          where=BODY),
    Param("channel_subset", "str", "Export just one channel group or channel of the "
          "audio stream, as one audio file: a group (front, back, side, center, lfe, "
          "surround) or a channel (FL, FR, FC, LFE, BL, BR, SL, SR, ...). Implies "
          "--split-channels and overrides --split-groups. Default: whole (every channel).",
          where=BODY, flags=("--channel",)),
    Param("include_lfe", "bool", "Include the LFE channel when splitting.", where=BODY,
          default=True, negative="--no-lfe"),
    Param("template", "str", "Output name template, e.g. "
          "'{show}/S{season}E{episode}_{title}_{timestamp}' (tokens in docs/CLI.md). "
          "Default: the settings value, else '{source}/{timestamp}_{cue}_{folder}'.",
          where=BODY),
    Param("default_sub_track", "int", "Subtitle track (s:N) to mark as the default "
          "in the saved video clip.", where=BODY),
)

# The waveform's Channels picker value (M18): item.peaks and item.snap.
_WAVE_CHAN = Param("chan", "str", "Just these channels, mixed to mono: a group (front, "
                   "back, side, center, lfe, surround) or one channel (FL, FR, FC, LFE, BL, "
                   "...). Default: whole (every channel).", flags=("--channel",))

# Orphaned machine transcripts (M21): also those of a media file replaced since.
_STALE = Param("stale", "bool", "Also transcripts of media files replaced since they were "
               "made (a re-encode or a new release under the same name).", default=False)

# Machine transcript lines (M21) in a script or search: mixed in (marked), left out, or alone.
_MACHINE = Param("machine", "str", "Machine transcript lines (whisper): include them "
                 "(marked as machine-made), exclude them, or search only them.",
                 default="include", choices=("include", "exclude", "only"), transcription=True)

_JOB_FOLLOW = (
    Param("wait", "bool", "Wait for the job to finish and show its result.",
          where=CLIENT, default=True),
    Param("out_dir", "str", "After waiting, download the job's files into this "
          "folder. Default: the settings value.", where=CLIENT),
)


# Send to LeadStinger by link: open it here, or only print it (an agent, or no desktop).
_OPEN_LINK = (
    Param("open", "bool", "Open the link on this machine (LeadStinger must be installed "
          "here); --no-open only prints it.", where=CLIENT, default=True),
)


COMMANDS: tuple[Command, ...] = (
    # --- server ---------------------------------------------------------------
    Command("server.health", "Show the version and which media tools are installed.",
            "GET", "/api/health", mode="both", shortcut="status",
            ui="Status line at the foot of every page"),
    Command("server.config", "Show the server's configuration (media roots, limits, "
            "subtitle languages).", "GET", "/api/config", ui="Loaded on start"),

    # --- updates (M24): is a newer release out? Nothing here updates anything ------------------
    Command("update.status", "Show this build (a release, or a dev build and the release it "
            "is based on), what the last check for updates found, the daily check's setting "
            "and how to update this install.", "GET", "/api/update", mode="both",
            ui="Settings ▸ Updates, and the notice by the version at the foot of every page"),
    Command("update.check", "Check for updates now: ask GitHub for the latest release and "
            "say whether it is newer than this build (only the request is sent, naming the "
            "version). It never updates anything.", "POST", "/api/update/check", mode="both",
            ui="Check for updates (Settings ▸ Updates)"),
    Command("update.settings", "Turn the server's daily check for updates on or off, for "
            "every browser. Once set, this wins over QC_UPDATE_CHECK.", "PUT",
            "/api/update/settings",
            params=(Param("daily", "bool", "Check once a day (--no-daily: only when asked).",
                          where=BODY, required=True),),
            ui="Check once a day (Settings ▸ Updates)"),

    # --- transcribe: an audio file sent to be heard (M21; LeadStinger's samples) -------------
    Command("transcribe.file", "Transcribe one audio file with whisper.cpp: its lines with "
            "word timings, in seconds inside the file. A server is sent the file and keeps "
            "nothing (a job at idle priority, queued behind other transcriptions; its caps "
            "are in server.health); run here, it is heard on this machine.",
            "POST", "/api/transcribe",
            params=(Param("file", "str", "Audio file (anything ffmpeg decodes).", where=FILE,
                          main=True, required=True),
                    Param("lang", "str", "Language code the audio is in. Default: the "
                          "server's (en); an English-only model (*.en) hears en only."),
                    Param("model", "str", "Whisper model. Default: the settings value, else "
                          "the server's (small.en).", choices=("small.en", "medium.en")),
                    _JOB_FOLLOW[0]),
            mode="both", response="job",
            ui="—",  # no web UI: an app's request (LeadStinger sends a sample)
            transcription=True),

    # --- library ----------------------------------------------------------------
    Command("library.roots", "List the media roots.", "GET", "/api/library/roots",
            ui="Library home"),
    Command("library.browse", "List a folder (no path: the media roots; 'yt:': YouTube "
            "items; an EPUB: its chapters).", "GET", "/api/library/browse",
            params=(Param("path", "str", "Folder, EPUB or 'yt:'.", main=True),),
            shortcut="ls", ui="Folder rows, breadcrumbs, Back"),
    Command("library.find", "Find files and folders by name.", "GET", "/api/library/search",
            params=(Param("query", "str", "Name to look for.", main=True, required=True),
                    Param("path", "str", "Only look inside this folder."),
                    Param("limit", "int", "Most results to return (max 200).", default=50)),
            ui="Library filter box"),

    # --- youtube -----------------------------------------------------------------
    Command("youtube.add", "Add a YouTube video by URL (fetches its transcript, not the "
            "video).", "POST", "/api/youtube",
            params=(Param("url", "str", "YouTube watch URL.", where=BODY, main=True,
                          required=True),) + _JOB_FOLLOW,
            response="job", ui="YouTube Add button"),
    Command("youtube.remove", "Remove a YouTube item (and any downloaded copy).",
            "DELETE", "/api/youtube/{video_id}",
            params=(Param("video_id", "str", "YouTube video id.", where=PATH, main=True,
                          required=True),),
            destructive=True, ui="YouTube row ✕"),
    Command("youtube.download", "Download a YouTube item's full video to the server.",
            "POST", "/api/youtube/{video_id}/download",
            params=(Param("video_id", "str", "YouTube video id.", where=PATH, main=True,
                          required=True),) + _JOB_FOLLOW,
            response="job", ui="⬇ Download video"),
    Command("youtube.delete-download", "Delete a YouTube item's downloaded video (the "
            "item stays).", "DELETE", "/api/youtube/{video_id}/download",
            params=(Param("video_id", "str", "YouTube video id.", where=PATH, main=True,
                          required=True),),
            destructive=True, ui="💾 Remove download"),

    # --- item ----------------------------------------------------------------------
    Command("item.info", "Show a file's streams, duration and subtitle tracks.",
            "GET", "/api/items",
            params=(Param("path", "str", "Media file.", main=True, required=True),
                    Param("langs", "str", "Preferred subtitle languages for picking the "
                          "best track, comma-separated (e.g. en,es).")),
            mode="both", shortcut="tracks", ui="Opening an item (Open in workspace, also on a search hit); stream selector"),
    Command("item.script", "Print a file's subtitle script (every cue with its times).",
            "GET", "/api/items/subtitles",
            params=(Param("path", "str", "Media file.", main=True, required=True),
                    Param("track", "int", "Subtitle track (s:N). Default: the best one."),
                    Param("offset", "float", "Shift every cue by this many seconds.",
                          default=0.0),
                    Param("fmt", "str", "json (cues with speakers) or vtt.", default="json",
                          choices=("json", "vtt")),
                    _MACHINE),
            ui="Script view; subtitle track picker"),
    Command("item.reindex", "Re-read a file's subtitles (or re-fetch a YouTube "
            "transcript), clearing its cache.", "POST", "/api/items/subtitles/reindex",
            params=(Param("path", "str", "Media file or yt:<id>.", main=True,
                          required=True),),
            ui="↻ Reindex subtitles (item)"),
    Command("item.fetch-subs", "Fetch subtitles from YouTube for one library video.",
            "POST", "/api/media/fetch-subs",
            params=(Param("path", "str", "Media file.", main=True, required=True),)
            + _JOB_FOLLOW,
            response="job", ui="⬇ Fetch subtitles from YouTube (item)"),
    Command("item.fetch-metadata", "Fetch a library video's missing YouTube metadata: "
            "thumbnail, .info.json, description and .nfo (the video isn't downloaded "
            "again; existing files stay).", "POST", "/api/media/fetch-metadata",
            params=(Param("path", "str", "Media file.", main=True, required=True),)
            + _JOB_FOLLOW,
            response="job", ui="⬇ Fetch metadata from YouTube (item)"),
    Command("item.link", "A link that opens a file in the web app at a moment, with a range "
            "selected (needs QC_PUBLIC_URL on the server).", "GET", "/api/items/link",
            params=(Param("path", "str", "Media file (or yt:<id>).", main=True, required=True),
                    Param("at", "float", "Seek to this many seconds. Default: the start of "
                          "--sel."),
                    Param("sel", "str", "Range to select, START-END in seconds "
                          "(e.g. 61.2-64.8)."),
                    Param("track", "int", "Subtitle track (s:N) to show.")),
            ui="Copy link (workspace selection; search hit)"),
    Command("item.peaks", "Waveform peaks of a span: min/max pairs as base64 int16 (raw "
            "samples when zoomed past one per bin). Long spans come from a cached overview "
            "built in the background (202 while it builds).", "GET", "/api/items/peaks",
            params=(Param("path", "str", "Media file, yt:<id> or <epub>#seg=N.", main=True,
                          required=True),
                    Param("start", "float", "Span start in seconds.", default=0.0),
                    Param("end", "float", "Span end in seconds. Default: the end of the file."),
                    Param("bins", "int", "How many min/max pairs (1-8192).", default=1000),
                    Param("audio", "int", "Audio stream (a:N).", default=0),
                    _WAVE_CHAN,
                    Param("keyframes", "bool", "Also list the video keyframes in the span "
                          "(spans up to 60 s): where a lossless cut can start.",
                          default=False)),
            ui="Waveform strip (workspace): drawing, zoom and pan"),
    Command("item.listen", "Hear a moment of a file: a small audio-only excerpt (mono AAC) "
            "of START..END, saved as a file, or played here with --play. The web app's "
            "search results play it in place (M26).", "GET", "/api/media/audio",
            params=(Param("path", "str", "Media file or yt:<id>.", main=True, required=True),
                    Param("start", "float", "Excerpt start in seconds.", required=True),
                    Param("end", "float", "Excerpt end in seconds (at most 120 s after "
                          "START).", required=True),
                    Param("audio", "int", "Audio stream (a:N). Default: the first."),
                    Param("out_dir", "str", "Folder to save <name>_<start>-<end>.aac into. "
                          "Default: the current folder (with --play: a temporary one).",
                          where=CLIENT),
                    Param("play", "bool", "Play the excerpt here with the system player "
                          "(afplay, ffplay, mpv or the desktop's opener) instead of keeping "
                          "the file.", where=CLIENT, default=False)),
            response="file", ui="Listen button on each search result row"),
    Command("item.snap", "The nearest zero crossing or quiet point to a time: where to put "
            "a cut so it starts without a click.", "GET", "/api/items/snap",
            params=(Param("path", "str", "Media file, yt:<id> or <epub>#seg=N.", main=True,
                          required=True),
                    Param("t", "float", "Time in seconds.", required=True, flags=("--at",)),
                    Param("mode", "str", "zero: nearest zero crossing; silence: nearest point "
                          "where the level drops below --db.", default="zero",
                          choices=("zero", "silence")),
                    Param("radius", "float", "How far to look, in seconds. Default: 0.01 for "
                          "zero, 1 for silence."),
                    Param("db", "float", "Quiet threshold in dBFS (silence mode).",
                          default=-45.0),
                    Param("audio", "int", "Audio stream (a:N).", default=0),
                    _WAVE_CHAN),
            ui="Waveform strip: Snap to zero crossing / silence while dragging a handle"),
    # Machine transcription (M21, D-037): only ever on request, at idle priority.
    Command("item.transcribe", "Transcribe a file's audio with whisper.cpp, for lines the "
            "subtitles leave out: a range (--start/--end), every gap between subtitle lines, "
            "or the whole file. Runs as a background job at idle priority; lines it hears are "
            "searchable and marked as machine-made.", "POST", "/api/items/transcribe",
            params=(Param("path", "str", "Media file.", where=BODY, main=True, required=True),
                    Param("mode", "str", "range (needs --start/--end), gaps (between subtitle "
                          "lines) or file (all of it). Default: range with --start, else gaps.",
                          where=BODY, choices=("range", "gaps", "file")),
                    Param("start", "float", "Range start in seconds.", where=BODY),
                    Param("end", "float", "Range end in seconds.", where=BODY),
                    Param("model", "str", "Whisper model. Default: the settings value, else "
                          "the server's (small.en).", where=BODY, choices=("small.en", "medium.en")),
                    Param("audio", "int", "Audio stream (a:N).", where=BODY, default=0),
                    Param("redo", "bool", "Transcribe again parts done before (e.g. with a "
                          "bigger model).", where=BODY, default=False)) + _JOB_FOLLOW,
            mode="both", response="job",
            ui="Transcribe selection (waveform); Fill gaps / Transcribe file (Machine transcript bar)", transcription=True),
    Command("item.transcript", "Show a file's machine transcript: the lines whisper heard, "
            "with what was transcribed.", "GET", "/api/items/transcript",
            params=(Param("path", "str", "Media file.", main=True, required=True),
                    Param("fmt", "str", "json, or srt / vtt to export the lines.",
                          default="json", choices=("json", "srt", "vtt")),
                    Param("lines", "str", "The stored transcript only: machine = the lines "
                          "no subtitle has (what transcript-copy writes), all = every line. "
                          "Default: the stored transcript and any copy in the library.",
                          choices=("machine", "all")),
                    Param("source", "str", "jellyfin: the path is as Jellyfin reports it "
                          "(mapped with Jellyfin's path map).", choices=("jellyfin",))),
            mode="both", ui="Machine transcript bar (workspace)", transcription=True),
    Command("item.transcript-clear", "Delete a file's machine transcript (not a copy in the "
            "library).", "DELETE", "/api/items/transcript",
            params=(Param("path", "str", "Media file.", main=True, required=True),),
            mode="both", destructive=True, ui="Machine transcript bar: Delete transcript", transcription=True),
    Command("item.transcript-copy", "Copy a file's machine transcript into the library as a "
            "subtitle sidecar, <name>.<lang>.whisper.srt, next to the file (writable folders "
            "only). From then on it also shows in the player's captions and in Jellyfin.",
            "POST", "/api/items/transcript/library",
            params=(Param("path", "str", "Media file.", where=QUERY, main=True,
                          required=True),),
            mode="both", destructive=True, ui="Machine transcript bar: Copy to library", transcription=True),
    Command("item.transcript-uncopy", "Remove the machine transcript sidecar (…whisper.srt) "
            "from the library; the transcript itself stays.", "DELETE",
            "/api/items/transcript/library",
            params=(Param("path", "str", "Media file.", main=True, required=True),),
            mode="both", destructive=True, ui="Machine transcript bar: Remove from library", transcription=True),

    # --- search ------------------------------------------------------------------------
    Command("search.item", "Search one file's dialogue.", "GET", "/api/search",
            params=(Param("query", "str", "Dialogue to look for.", main=True, required=True),
                    Param("path", "str", "Media file (or subtitle file's video).",
                          flags=("--video", "-v")),
                    Param("track", "int", "Subtitle track (s:N). Default: the best one."),
                    Param("limit", "int", "Most matches to return.", default=10,
                          flags=("-n",)),
                    *_SEARCH_TUNING,
                    _MACHINE,
                    Param("subs", "str", "Subtitle file to search instead of the video's.",
                          where=CLIENT, flags=("-s",), local_only=True),
                    Param("langs", "str", "Preferred subtitle languages, comma-separated.",
                          where=CLIENT, local_only=True)),
            mode="both", shortcut="search", ui="Top-bar search, scope This video"),
    Command("search.folder", "Search dialogue across every file in one or more folders.",
            "GET", "/api/search/folder",
            params=(Param("query", "str", "Dialogue to look for.", main=True, required=True),
                    Param("path", "list[str]", "Folder(s) to search (repeat for several).",
                          required=True),
                    Param("limit", "int", "Most matches per file.", default=5,
                          flags=("-n",)),
                    *_SEARCH_TUNING,
                    _MACHINE),
            ui="Top-bar search, scope This folder / Whole library"),

    # --- index -------------------------------------------------------------------------
    Command("index.status", "Show how many files in a folder have cached subtitles.",
            "GET", "/api/search/folder/index-status",
            params=(Param("path", "str", "Folder.", main=True, required=True),),
            ui="Dialogue index card"),
    Command("index.lines", "Show the line index: how many cached subtitle files a "
            "library-wide line search can narrow down by word, and how far filling it in "
            "for files cached before it existed has got (it starts with the server).",
            "GET", "/api/search/line-index"),
    Command("index.build", "Cache the subtitles of every file in a folder (prints "
            "progress).", "POST", "/api/search/folder/index",
            params=(Param("path", "str", "Folder.", main=True, required=True),
                    Param("force", "bool", "Re-read files already cached.", default=False)),
            response="lines", ui="Index N files; Re-index all (Dialogue index card)"),
    Command("index.library", "Index every file under the library roots (or one folder of "
            "any size) that isn't indexed yet, as a background job: one file at a time at "
            "idle priority, cancellable, and a rerun resumes where the last one stopped "
            "(files indexed, or known to have no subtitles, are skipped). Only ever on "
            "request.", "POST", "/api/search/library/index",
            params=(Param("path", "str", "Folder to index instead of the whole library.",
                          main=True),
                    Param("wait", "bool", "Wait for the job to finish and show its result "
                          "(a whole library takes many hours; Ctrl-C cancels it).",
                          where=CLIENT, default=False)),
            response="job",
            ui="Index the whole library (Dialogue index card, library root); Index N files "
               "in the background (a folder over 500 files); ✕ Cancel"),
    Command("index.library-status", "Show the library index job: the one running, and "
            "how far the last run got (kept across restarts).", "GET",
            "/api/search/library/index",
            ui="Dialogue index card (library root)"),
    Command("index.library-failures", "List every file the last library index run (or "
            "the one running) failed on, with its reason: grouped by reason and counted, "
            "the most common first (kept across restarts).", "GET",
            "/api/search/library/index/failures",
            ui="Failed files (Dialogue index card, library root)"),
    Command("index.file", "Re-index files whose subtitles changed (what the Bazarr, "
            "Sonarr and Radarr hooks call): media or subtitle files, in the caller's own "
            "paths (the server's QC_PATH_MAP maps them). Queued, each once, and re-indexed "
            "by one job at idle priority; a file already current is left alone.", "POST",
            "/api/index/file",
            # In the body: hundreds of paths in a query string meet HTTP 414 (PA-5).
            params=(Param("path", "list[str]", "Media or subtitle file(s); a subtitle "
                          "file's media file is found next to it.", where=BODY,
                          main=True, required=True),
                    Param("force", "bool", "Re-read files even when their index is "
                          "current.", where=BODY, default=False)),
            ui="Re-index them (the changed-subtitles banner in a folder and in search "
               "results)"),
    Command("index.file-status", "Show the re-index hooks' queue: the job draining it, "
            "the files waiting, and the last results.", "GET", "/api/index/file",
            ui="—"),
    Command("index.changes", "Show the files whose subtitles changed since they were "
            "indexed, as the hourly timestamp-only check (and the folders viewed since) "
            "found them. It only checks: nothing is re-indexed until you ask.", "GET",
            "/api/index/changes", ui="Index out of date: N files (library home)"),
    Command("index.reindex-changed", "Re-index every file `index.changes` lists, in the "
            "background at idle priority, one at a time.", "POST",
            "/api/index/changes/reindex",
            ui="Re-index them (the Index out of date badge)"),
    Command("index.fetch-subs", "Fetch missing YouTube subtitles for every video in a "
            "folder.", "POST", "/api/search/folder/fetch-subs",
            params=(Param("path", "str", "Folder.", main=True, required=True),)
            + _JOB_FOLLOW,
            response="job", ui="⬇ Fetch missing YouTube subtitles; ✕ Cancel"),
    Command("index.fetch-metadata", "Fetch missing YouTube metadata (thumbnail, .info.json, "
            "description, .nfo) for every video in a folder.", "POST",
            "/api/search/folder/fetch-metadata",
            params=(Param("path", "str", "Folder.", main=True, required=True),)
            + _JOB_FOLLOW,
            response="job", ui="⬇ Fetch missing YouTube metadata; ✕ Cancel"),
    Command("index.transcribe", "Transcribe a folder's files with whisper.cpp, one after "
            "another at idle priority: whole files that have no subtitles (audio without a "
            "transcript included), or the gaps between every file's subtitle lines. Only ever "
            "on request; cancel it like any job.", "POST", "/api/search/folder/transcribe",
            params=(Param("path", "str", "Folder.", where=BODY, main=True, required=True),
                    Param("mode", "str", "nosubs: whole files with no subtitles; gaps: every "
                          "file's gaps between subtitle lines.", where=BODY, default="nosubs",
                          choices=("nosubs", "gaps")),
                    Param("model", "str", "Whisper model. Default: the settings value, else "
                          "the server's (small.en).", where=BODY,
                          choices=("small.en", "medium.en"))) + _JOB_FOLLOW,
            response="job",
            ui="Transcribe files without subtitles; Fill gaps in every file (Dialogue index "
               "card); ✕ Cancel", transcription=True),
    Command("index.transcript-orphans", "List the stored machine transcripts no file needs "
            "any more: their media file was deleted (with --stale, also replaced since), or "
            "they can't be read. Deletes nothing.", "GET", "/api/transcripts/orphans",
            params=(_STALE,), mode="both",
            ui="Library home: the orphaned transcripts count", transcription=True),
    Command("index.transcript-clean", "Delete the stored machine transcripts "
            "`index.transcript-orphans` lists. Never runs on its own; copies in the library "
            "stay. A disk that isn't mounted counts as nothing deleted.", "POST",
            "/api/transcripts/clean", params=(_STALE,), mode="both", destructive=True,
            ui="Library home: Remove orphaned transcripts", transcription=True),
    # --- clip -----------------------------------------------------------------------------
    Command("clip.create", "Cut a clip: around a line of dialogue (QUERY) or between "
            "--start and --end.", "POST", "/api/clip",
            params=(Param("query", "str", "Dialogue to locate and clip.", where=BODY,
                          main=True),
                    Param("path", "str", "Media file to cut from.", where=BODY,
                          required=True, flags=("--video", "-v")),
                    Param("start", "float", "Clip start in seconds (instead of a query).",
                          where=BODY),
                    Param("end", "float", "Clip end in seconds. Default: end of file.",
                          where=BODY),
                    Param("match_index", "int", "Which ranked match to cut (0 = best).",
                          where=BODY, default=0, flags=("--index", "-i")),
                    # The search --index counts in, tuned as search.item's.
                    *(replace(p, where=BODY) for p in _SEARCH_TUNING),
                    Param("track", "int", "Subtitle track (s:N) to search.", where=BODY),
                    Param("cue_text", "str", "Dialogue for the {cue} name token when "
                          "clipping by --start/--end.", where=BODY),
                    Param("before", "float", "Seconds of padding before the line.",
                          where=BODY, default=2.0, flags=("-b",)),
                    Param("after", "float", "Seconds of padding after the line.",
                          where=BODY, default=2.0, flags=("-a",)),
                    *_CLIP_OPTIONS,
                    _BURN_LINES,
                    *_JOB_FOLLOW,
                    Param("subs", "str", "Subtitle file (else sidecar/embedded).",
                          where=CLIENT, flags=("-s",), local_only=True),
                    Param("langs", "str", "Preferred subtitle languages, comma-separated.",
                          where=CLIENT, local_only=True),
                    Param("pick", "bool", "Choose one or more matches interactively.",
                          where=CLIENT, default=False, flags=("-p",), local_only=True),
                    Param("limit", "int", "How many matches to offer with --pick.",
                          where=CLIENT, default=10, flags=("-n",), local_only=True),
                    Param("out", "str", "Output path (one clip only).", where=CLIENT,
                          flags=("-o",), local_only=True),
                    Param("yes", "bool", "Skip confirmation prompts.", where=CLIENT,
                          default=False, flags=("-y",), local_only=True),
                    Param("hwaccel", "bool", "Hardware-encode video re-encodes (VAAPI). "
                          "Default: auto-detect.", where=CLIENT, local_only=True),
                    Param("vaapi_device", "str", "VAAPI render node for --hwaccel.",
                          where=CLIENT, default="/dev/dri/renderD128", local_only=True)),
            mode="both", response="job", shortcut="clip",
            ui="✂ Make clip (with its options); ✂ on a search hit"),
    Command("clip.batch", "Cut one clip per JSON line on stdin: search hits, bookmarks "
            "or clips-library entries (pipe from search.folder, bookmark.list or "
            "clips.list with --json). With --crop, a row with no video is skipped.", None, None,
            params=(Param("path", "str", "Media file for hits that don't carry one "
                          "(search.item results).", where=CLIENT),
                    *_CLIP_OPTIONS, *_JOB_FOLLOW),
            mode="client", ui="Clip selected / Export selected (search, bookmarks, clips)"),
    Command("clip.nowplaying", "Clip the line just heard on a Jellyfin client: the cue at or "
            "before its playhead (less --back seconds), cut like clip.create. Needs Jellyfin "
            "on the server.", None, None,
            params=(Param("session", "str", "Which session: its id, or part of its device, "
                          "user or client name. Default: the only one playing a library "
                          "file.", where=CLIENT, flags=("-S",)),
                    Param("back", "float", "Seconds before the playhead to look for the "
                          "line (the playhead lags a few seconds while playing).",
                          where=CLIENT, default=0.0),
                    Param("lines", "int", "How many lines to clip, ending with that one.",
                          where=CLIENT, default=1, flags=("-n",)),
                    Param("before", "float", "Seconds of padding before the line.",
                          where=CLIENT, default=2.0, flags=("-b",)),
                    Param("after", "float", "Seconds of padding after the line.",
                          where=CLIENT, default=2.0, flags=("-a",)),
                    *(Param(p.name, p.type, p.help, where=CLIENT, default=p.default,
                            choices=p.choices, flags=p.flags, negative=p.negative)
                      for p in _CLIP_OPTIONS),
                    *_JOB_FOLLOW),
            mode="client", response="job",
            ui="Now playing card and scope: open at the playhead, then ✂ Make clip"),

    Command("clip.still", "Save one frame of a video as a picture, at full size, filed like "
            "a clip: the frame a player shows at --at.", "POST", "/api/clip/still",
            params=(Param("path", "str", "Video to take the frame from.", where=BODY,
                          main=True, required=True),
                    Param("at", "float", "The time of the frame, in seconds (e.g. a search "
                          "hit's start).", where=BODY, required=True),
                    Param("format", "str", "Picture format.", where=BODY, default="png",
                          choices=("png", "jpeg")),
                    Param("burn_subs", "bool", "Draw the subtitle line on screen at --at into "
                          "the picture, as clip.create does: one of the lines search reads "
                          "(--track picks others). Fails when there is none.",
                          where=BODY, default=False),
                    *(p for p in _CLIP_OPTIONS if p.name in ("burn_size", "burn_position")),
                    _BURN_LINES,
                    Param("track", "int", "Subtitle track (s:N) for --burn-subs.", where=BODY),
                    Param("cue_text", "str", "Dialogue for the {cue} name token.", where=BODY),
                    Param("crop", "str", "Crop the picture, as clip.create does: a ratio "
                          "(9:16, 1:1, 4:5, 16:9 or any W:H), or a rectangle X,Y,W,H in "
                          "percent of it.", where=BODY),
                    next(p for p in _CLIP_OPTIONS if p.name == "crop_at"),
                    Param("resolution", "str", "Make the picture fit 1920x1080 or 1280x720, "
                          "as clip.create does. Default: original.", where=BODY,
                          choices=tuple(RESOLUTIONS)),
                    next(p for p in _CLIP_OPTIONS if p.name == "template"),
                    *_JOB_FOLLOW,
                    Param("subs", "str", "Subtitle file for --burn-subs (else "
                          "sidecar/embedded).", where=CLIENT, flags=("-s",), local_only=True),
                    Param("out", "str", "Output path. Default: named like a clip, next to "
                          "the video.", where=CLIENT, flags=("-o",), local_only=True)),
            mode="both", response="job",
            ui="Save frame (Selection panel), with Burn in subtitles (its Size, Position and "
            "edited lines), Crop, Resolution and Frame format"),

    Command("clip.estimate", "About how large a re-encoded video clip will be, before cutting "
            "it: the options that change its size, as clip.create takes them. Worked out from "
            "the source's own bitrate there; the clip can be half that size or twice it.",
            "GET", "/api/clip/estimate",
            params=(Param("path", "str", "Video to cut from.", main=True, required=True),
                    Param("start", "float", "Clip start in seconds.", default=0.0),
                    Param("end", "float", "Clip end in seconds. Default: end of file."),
                    Param("before", "float", "Seconds of padding before the start.",
                          default=2.0, flags=("-b",)),
                    Param("after", "float", "Seconds of padding after the end.",
                          default=2.0, flags=("-a",)),
                    *(replace(p, where=QUERY) for p in _CLIP_OPTIONS if p.name in (
                        "audio_tracks", "crop", "crop_at", "resolution", "quality"))),
            mode="both", ui="The size beside Quality in the clip options"),

    # --- jellyfin --------------------------------------------------------------------------
    Command("jellyfin.sessions", "What each Jellyfin client is playing: device, title, "
            "playhead and the file in the library, and whether jellyfin.play can start "
            "something on it.", "GET", "/api/jellyfin/sessions",
            params=(Param("all", "bool", "Also list the clients with nothing playing (the "
                          "ones jellyfin.play can use, and the ones it can't).",
                          default=False, flags=("-a",)),),
            shortcut="nowplaying", ui="Now playing card (library) and scope (search box); "
                                      "the device list of Play on…"),
    Command("jellyfin.play", "Play a library file on a Jellyfin client (a TV app, Jellyfin "
            "in a browser), starting at a time: e.g. a little before a line found here. A "
            "client already playing that file seeks there. Infuse can't be controlled.",
            "POST", "/api/jellyfin/play",
            params=(Param("path", "str", "Media file under the media roots.", where=BODY,
                          main=True, required=True),
                    Param("session", "str", "Which client: a session id from "
                          "jellyfin.sessions --all, or part of its device, user or client "
                          "name.", where=BODY, required=True, flags=("-S",)),
                    Param("at", "float", "Where to start, in seconds.", where=BODY,
                          default=0.0),
                    Param("subtitles", "str", "Turn these subtitles on once it plays: a "
                          "language code such as eng (or en), with a region or script to "
                          "get that one (pt-BR, zh-Hant, es-419).", where=BODY),
                    Param("track", "int", "The embedded subtitle track (s:N) the line was "
                          "found in, so that one is the one turned on.", where=BODY)),
            ui="Play on… (a search hit, a match in the workspace, the workspace selection)"),
    Command("jellyfin.lookup", "What Jellyfin knows about a library file or folder: its "
            "title, series, season, episode, year, ids and artwork, and the values its "
            "clip names get.", "GET", "/api/jellyfin/lookup",
            params=(Param("path", "str", "File or folder under the media roots.", main=True,
                          required=True),),
            ui="Posters and titles on library rows, the workspace header and Now playing"),
    Command("jellyfin.reindex", "Rebuild the path index from Jellyfin now (it is rebuilt "
            "hourly on its own), e.g. after adding media.", "POST", "/api/jellyfin/index",
            ui="—"),

    # --- play targets (paired apps that play the lines they are sent) ------------------------
    Command("play.targets", "List the play targets: paired apps (a TV remote app) waiting "
            "for lines to play, e.g. in VLC.", "GET", "/api/play/targets",
            ui="The paired TV apps in Play on…"),
    Command("play.send", "Play a library file on a play target from a time. Waits up to "
            "10 s for the target to take it (409 when it isn't listening) and reports what "
            "it did.", "POST", "/api/play/targets/{target_id}",
            params=(Param("path", "str", "Media file under the media roots.", where=BODY,
                          main=True, required=True),
                    Param("target_id", "str", "Which target: an id from play.targets.",
                          where=PATH, required=True, flags=("-T",)),
                    Param("at", "float", "Where to start, in seconds.", where=BODY,
                          default=0.0),
                    Param("subtitles", "str", "Turn these subtitles on: a language code "
                          "such as eng (or en), with a region or script to get that one "
                          "(pt-BR, zh-Hant, es-419).", where=BODY),
                    Param("track", "int", "The embedded subtitle track (s:N) the line was "
                          "found in.", where=BODY)),
            ui="Play on… (a paired TV app in the list)"),

    # --- media links ---------------------------------------------------------------------
    Command("media.link", "A short-lived signed link (6 h) to a library file that a player "
            "such as VLC opens with no token, Range requests and all, and one to its "
            "subtitles as SRT or WebVTT; with --start, a playlist that starts there. A paired "
            "app needs the media.link scope.",
            "GET", "/api/media/link",
            params=(Param("path", "str", "Media file under the media roots.", main=True,
                          required=True),
                    Param("subtitles", "str", "Also link the subtitles in this language "
                          "(e.g. eng): the first non-forced track, a sidecar first.",
                          flags=("-s",)),
                    Param("track", "int", "Link this subtitle track instead (the one a "
                          "line was found in).", flags=("-t",)),
                    Param("subtitles_format", "str", "The subtitles' format.",
                          default="srt", choices=("srt", "vtt")),
                    Param("start", "float", "Start here (s): the link is then an HLS "
                          "playlist of the whole file that begins at the keyframe at or "
                          "before it, for players that take no start time.")),
            ui="—"),

    # --- jobs ------------------------------------------------------------------------------
    Command("job.list", "List jobs of every kind: all queued and running ones, then the 20 "
            "that ended last.", "GET", "/api/jobs",
            params=(Param("active", "bool", "Only the queued and running ones (none listed: "
                          "the server is idle).", default=False),),
            shortcut="jobs", ui="Jobs popover"),
    Command("job.get", "Show one job.", "GET", "/api/jobs/{job_id}",
            params=(Param("job_id", "str", "Job id.", where=PATH, main=True,
                          required=True),),
            ui="Job progress polling"),
    Command("job.wait", "Wait for a job to finish.", None, None,
            params=(Param("job_id", "str", "Job id.", where=CLIENT, main=True,
                          required=True),
                    Param("out_dir", "str", "Download the job's files into this folder.",
                          where=CLIENT)),
            mode="client", ui="Job progress polling"),
    Command("job.cancel", "Cancel a queued or running job, or forget a finished one.",
            "DELETE", "/api/jobs/{job_id}",
            params=(Param("job_id", "str", "Job id.", where=PATH, main=True,
                          required=True),),
            destructive=True,
            ui="Cancel / Dismiss in the Jobs popover; ✕ Cancel (folder subtitle fetch)"),
    Command("job.download", "Download a finished job's file (all files if FILENAME is "
            "omitted).", "GET", "/api/jobs/{job_id}/download/{filename}",
            params=(Param("job_id", "str", "Job id.", where=PATH, main=True,
                          required=True),
                    Param("filename", "str", "File name from the job's result.",
                          where=PATH, main=True),
                    Param("out_dir", "str", "Folder to save into.", where=CLIENT,
                          default=".")),
            response="file", ui="⤓ link after a clip finishes"),

    # --- bookmarks -------------------------------------------------------------------------
    Command("bookmark.list", "List bookmarks (all, or one file's).", "GET",
            "/api/bookmarks",
            params=(Param("path", "str", "Only this file's bookmarks."),),
            ui="Bookmarks view; item bookmark list"),
    Command("bookmark.add", "Save a range as a bookmark.", "POST", "/api/bookmarks",
            params=(Param("path", "str", "Media file.", where=BODY, main=True,
                          required=True),
                    Param("start", "float", "Range start in seconds.", where=BODY,
                          required=True),
                    Param("end", "float", "Range end in seconds.", where=BODY,
                          required=True),
                    Param("label", "str", "Name for the bookmark.", where=BODY,
                          default=""),
                    Param("before", "float", "Saved padding before.", where=BODY,
                          default=0.0),
                    Param("after", "float", "Saved padding after.", where=BODY,
                          default=0.0),
                    Param("sub_track", "int", "Subtitle track (s:N) to remember.",
                          where=BODY),
                    Param("audio_track", "int", "Audio track (a:N) to remember.",
                          where=BODY),
                    Param("channel_subset", "str", "Channel group or channel to remember.",
                          where=BODY),
                    Param("cue", "str", "The dialogue, for the {cue} name token.",
                          where=BODY, default="")),
            ui="★ Save bookmark; ★ on a search hit"),
    Command("bookmark.update", "Rename a bookmark or change its padding.", "PATCH",
            "/api/bookmarks/{bookmark_id}",
            params=(Param("bookmark_id", "str", "Bookmark id.", where=PATH, main=True,
                          required=True),
                    Param("label", "str", "New name.", where=BODY),
                    Param("before", "float", "New padding before.", where=BODY),
                    Param("after", "float", "New padding after.", where=BODY)),
            destructive=True, ui="Bookmark −/+ buffer"),
    Command("bookmark.delete", "Delete a bookmark.", "DELETE",
            "/api/bookmarks/{bookmark_id}",
            params=(Param("bookmark_id", "str", "Bookmark id.", where=PATH, main=True,
                          required=True),),
            destructive=True, ui="Bookmark ✕"),
    Command("bookmark.clear", "Delete every bookmark.", "DELETE", "/api/bookmarks",
            destructive=True, ui="Clear all"),
    Command("bookmark.batch", "Bookmark one search hit per JSON line on stdin (pipe "
            "from search.folder --json).", None, None,
            params=(Param("path", "str", "Media file for hits that don't carry one.",
                          where=CLIENT),),
            mode="client", ui="Bookmark selected"),

    # --- clips library ---------------------------------------------------------------------
    Command("clips.list", "List finished clips and LeadStinger set files (a folder of the "
            "clips library, or everything under it), each with its metadata: source, line, "
            "show and episode, codec, channels, duration.",
            "GET", "/api/clips",
            params=(Param("folder", "str", "Subfolder of the clips library.", main=True),
                    Param("recursive", "bool", "Everything under the folder, not just its "
                          "own files.", default=False, flags=("-r",)),
                    Param("q", "str", "Only entries whose line, title, show or file name "
                          "has every word of this.", flags=("--query",)),
                    Param("kind", "str", "Only this kind of entry.",
                          choices=("audio", "video", "gif", "image", "set")),
                    Param("since", "str", "Only entries added after this cursor (the "
                          "cursor of an earlier listing)."),
                    Param("sort", "str", "Order: by path, or newest first.", default="name",
                          choices=("name", "newest"))),
            ui="Clips view"),
    Command("clips.download", "Download a clip or set file from the clips library.", "GET",
            "/api/clips/download/{clip_path}",
            params=(Param("clip_path", "str", "Path inside the clips library.", where=PATH,
                          main=True, required=True),
                    Param("as", "str", "Convert the clip (no cut) to a full-mix FLAC "
                          "keeping its channels; not for set files.", choices=("flac",)),
                    Param("out_dir", "str", "Folder to save into.", where=CLIENT,
                          default=".")),
            response="file", ui="Clip Download link"),
    Command("clips.backfill", "Give clips cut before metadata sidecars existed a best-effort "
            "one (ffprobe, the file name, Jellyfin); re-attach moved clips' sidecars and "
            "drop those of deleted clips. Safe to run again.", "POST", "/api/clips/backfill",
            params=_JOB_FOLLOW, response="job", destructive=True, ui="—"),

    # --- LeadStinger (M14): hand clips to the soundboard ------------------------------------
    Command("leadstinger.set", "Make a LeadStinger set file (.lsset) from JSON lines on stdin: "
            "search hits, bookmarks or clips-library entries, each cut as FLAC with its "
            "padding and trimmed to its line. When the server can name its address, it then "
            "opens the set's leadstinger://quip link, so LeadStinger imports it as tiles.",
            "POST", "/api/leadstinger/set",
            params=(Param("name", "str", "The set's name in LeadStinger. Default: the movie "
                          "or show, else QuipClipper and the date.", where=BODY, main=True),
                    Param("before", "float", "Seconds of padding before each line (a "
                          "bookmark's own padding wins); kept as handle audio around the "
                          "tile's trim.", where=CLIENT, default=0.0),
                    Param("after", "float", "Seconds of padding after each line.",
                          where=CLIENT, default=0.0),
                    Param("path", "str", "Media file for hits that don't carry one "
                          "(search.item results).", where=CLIENT),
                    Param("hosted", "bool", "Also keep the set on the server as a hosted "
                          "set (sets.list); the job's result names it as set.", where=BODY,
                          default=False),
                    *_JOB_FOLLOW, *_OPEN_LINK),
            mode="client", response="job",
            ui="Send to LeadStinger button beside Make clip (when the server can't name "
               "its own address), the toggle beside Clip / Export selected, or the Send to "
               "LeadStinger button on a search result row (no address: a one-tile set)"),
    Command("leadstinger.send", "Put the clips on stdin straight into LeadStinger on this "
            "machine: a new set, or appended to an existing one with --set.", None, None,
            params=(Param("name", "str", "The new set's name (ignored with --set). "
                          "Default: the movie or show, else QuipClipper and the date.",
                          where=CLIENT, main=True),
                    Param("set", "str", "Append to this existing LeadStinger set instead of "
                          "importing a new one.", where=CLIENT),
                    Param("before", "float", "Seconds of padding before each line (a "
                          "bookmark's own padding wins); kept as handle audio around the "
                          "tile's trim.", where=CLIENT, default=0.0),
                    Param("after", "float", "Seconds of padding after each line.",
                          where=CLIENT, default=0.0),
                    Param("path", "str", "Media file for hits that don't carry one.",
                          where=CLIENT),
                    Param("leadstinger_cli", "str", "The leadstinger-cli program.",
                          where=CLIENT, default="leadstinger-cli"),
                    Param("data_dir", "str", "LeadStinger library folder (its --data-dir).",
                          where=CLIENT)),
            mode="client", ui="—"),

    Command("leadstinger.quip", "Send one line to LeadStinger: cut it as FLAC with its padding "
            "into the clips library (LeadStinger/) and open its leadstinger://quip link, so "
            "LeadStinger downloads it into a tile trimmed to the line. The link names "
            "QC_PUBLIC_URL, else the advertised URL, else the address this CLI reached the "
            "server at.", "POST", "/api/leadstinger/quip",
            params=(Param("path", "str", "Media file the line is in.", where=BODY, main=True,
                          required=True),
                    Param("start", "float", "Where the line starts (seconds).", where=BODY,
                          required=True),
                    Param("end", "float", "Where the line ends (seconds).", where=BODY,
                          required=True),
                    Param("title", "str", "The tile's title, usually the line.", where=BODY),
                    Param("before", "float", "Seconds of padding before the line, kept as "
                          "handle audio around the tile's trim.", where=BODY, default=2.0),
                    Param("after", "float", "Seconds of padding after the line.", where=BODY,
                          default=2.0),
                    Param("set", "str", "LeadStinger set to put the tile in (made if missing; "
                          "default: its current set).", where=BODY),
                    Param("track", "int", "Subtitle track (s:N) whose lines ride along as "
                          "the clip's cues. Default: the best one.", where=BODY),
                    *_OPEN_LINK),
            mode="client", response="job",
            ui="Send to LeadStinger button beside Make clip, the toggle with Clip / Export "
               "selected on one line, or the Send to LeadStinger button on a search result row"),
    Command("leadstinger.link", "The leadstinger://quip link for a clip already in the clips "
            "library, opened here so LeadStinger downloads it into a new tile (a set file, "
            ".lsset: its tiles, as a set; no --title, --start, --end or --set). The server it "
            "names is chosen as for leadstinger.quip.", "GET", "/api/leadstinger/link",
            params=(Param("clip", "str", "Path inside the clips library (as clips.download "
                          "takes it).", main=True, required=True),
                    Param("title", "str", "The tile's title (default: the file name)."),
                    Param("start", "float", "Trim start inside the clip (seconds)."),
                    Param("end", "float", "Trim end inside the clip (seconds)."),
                    Param("set", "str", "LeadStinger set to put the tile in (made if missing; "
                          "default: its current set)."),
                    *_OPEN_LINK),
            mode="client",
            ui="Send to LeadStinger on a clip or set row (Clips library), or the toggle "
               "with Export selected on one clip"),

    Command("leadstinger.connect", "Open LeadStinger's Connect prompt for this server (a "
            "leadstinger://pair link): LeadStinger asks to connect, then pairs, so nobody "
            "pastes a token. The server is QC_PUBLIC_URL, else the advertised URL, else the "
            "address this CLI reached it at.", None, None,
            params=_OPEN_LINK, mode="client",
            ui="Connect LeadStinger (Settings ▸ Connected apps)"),

    # --- hosted LeadStinger sets (M28): kept here, pulled and pushed by LeadStinger ---------
    Command("sets.list", "List the hosted LeadStinger sets: id, name, revision, when each "
            "was made and last changed, its tiles and bytes.", "GET", "/api/sets",
            ui="Sets (main navigation)"),
    Command("sets.get", "Show one hosted set: its summary, its LeadStinger manifest (one "
            "set; tiles name their clips as media/SHA256.EXT) and its media files.",
            "GET", "/api/sets/{set_id}",
            params=(Param("set_id", "str", "Set id (from sets.list).", where=PATH,
                          main=True, required=True),),
            ui="Sets ▸ a set (opens the set editor)"),
    Command("sets.media", "Download one of a hosted set's clips or pictures by its name "
            "(SHA256.EXT, as the manifest names it) or its bare hash.", "GET",
            "/api/sets/{set_id}/media/{media_name}",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("media_name", "str", "SHA256.EXT or the bare hash.", where=PATH,
                          main=True, required=True),
                    Param("out_dir", "str", "Folder to save into.", where=CLIENT,
                          default=".")),
            response="file", ui="Set editor ▸ Play (audition a pad)"),
    Command("sets.download", "Download a hosted set as a LeadStinger set file (.lsset), its "
            "clips named after their tiles, for LeadStinger's File > Import Set.", "GET",
            "/api/sets/{set_id}/lsset",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("linked", "bool", "Put the sets its actions reach into in the same "
                          "file, so those actions work in LeadStinger.", default=False),
                    Param("out_dir", "str", "Folder to save into.", where=CLIENT,
                          default=".")),
            response="file", ui="Sets ▸ Download, With linked sets"),
    Command("sets.new", "Make a new, empty hosted set for the web editor (or sets.edit) to "
            "fill (a taken name gets a number).", "POST", "/api/sets/new",
            params=(Param("name", "str", "The set's name. Default: Set.", where=BODY,
                          main=True),
                    Param("columns", "int", "Pads to a row (1-12), LeadStinger's row size.",
                          where=BODY, default=5)),
            ui="Sets ▸ New set"),
    Command("sets.upload", "Upload a LeadStinger set file (.lsset or a zipped pack folder): "
            "each set in it becomes a new hosted set (a taken name gets a number).", "POST",
            "/api/sets",
            params=(Param("file", "str", "The set file.", where=FILE, main=True,
                          required=True),
                    Param("name", "str", "Name the set this (a file with one set only).")),
            ui="Sets ▸ Upload set file"),
    Command("sets.replace", "Replace a hosted set with the one set in a set file. Refused "
            "(409, with the set's revision) unless --base-revision is its revision now.",
            "PUT", "/api/sets/{set_id}",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("file", "str", "The set file (one set).", where=FILE, main=True,
                          required=True),
                    Param("base_revision", "int", "The revision you read and changed.",
                          required=True)),
            destructive=True, ui="—"),
    Command("sets.manifest", "Replace a hosted set's manifest with a JSON file (what sets.get "
            "shows as manifest, edited). It may name only media the set has (sets.add-media "
            "first); media it no longer names are removed. 409 when --base-revision is stale.",
            "PUT", "/api/sets/{set_id}/manifest",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("file", "str", "The manifest (JSON).", where=FILE, main=True,
                          required=True),
                    Param("base_revision", "int", "The revision you read and changed.",
                          required=True)),
            destructive=True, ui="Set editor ▸ Save"),
    Command("sets.edit", "Change a hosted set as the web editor does: arrange its pads "
            "(move, blank, unblank, remove), set a pad's title, emoji, colour, trim, volume, "
            "gain, fades, loop, press options, vamp, markers, picture and subtitles, what an action pad does and "
            "its targets (also pads of other hosted sets), add a pad or give one a new "
            "clip, rename it. Reads the set, applies each --op in order and writes the whole manifest "
            "back (409 when it changed since). Every field it doesn't change is kept. "
            "Operations: move TILE slot|gap ROW:SLOT, move TILE row ROW, blank ROW:SLOT, "
            "unblank ROW:SLOT, remove TILE, set TILE FIELD=VALUE, marker TILE add SECONDS [NAME], "
            "marker TILE set N at=SECONDS|name=NAME, marker TILE remove N, "
            "subtitle TILE add START[,END] TEXT, subtitle TILE set N text=TEXT|start=SECONDS|"
            "end=SECONDS|at=SECONDS, subtitle TILE remove N, subtitle TILE clear, "
            "action TILE kind=play|fade|stop|pause|play_on, action TILE fade=SECONDS, "
            "action TILE off, target TILE add PAD|all|SET_ID:PAD|SET_ID [OFFSET], "
            "target TILE set N offset=SECONDS, target TILE move N PLACE, target TILE remove N, "
            "add media/SHA.EXT [TITLE], add action KIND [TITLE], file TILE media/SHA.EXT, name NAME (from 0; docs/MANUAL.md, Sets).", None, None,
            params=(Param("set_id", "str", "Set id.", main=True, required=True),
                    Param("op", "list[str]", "One operation (repeat for more, applied in "
                          "order), e.g. 'move 3 slot 0:1' or 'set 2 trim_start=0.5'.",
                          flags=("-o",), required=True),
                    Param("base_revision", "int", "Refuse (409) unless the set is at this "
                          "revision. Default: the revision it reads."),
                    Param("dry_run", "bool", "Print the changed manifest; write nothing.",
                          default=False)),
            mode="client", destructive=True,
            ui="Set editor: drag or Ctrl+arrow a pad, blanks, the inspector (Save writes "
               "them)"),
    Command("sets.add-media", "Add a clip or picture to a hosted set's media, for the next "
            "sets.manifest to name (the reply gives its media/SHA256.EXT). The revision "
            "doesn't change.", "POST", "/api/sets/{set_id}/media",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("file", "str", "Audio or picture file.", where=FILE, main=True,
                          required=True),
                    Param("ext", "str", "Its type, e.g. flac. Default: told from its "
                          "first bytes.")),
            ui="Set editor ▸ Add pads / Replace clip / Add picture"),
    Command("sets.add-tile", "Add a tile playing an audio file at the end of a hosted set.",
            "POST", "/api/sets/{set_id}/tiles",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("file", "str", "Audio file.", where=FILE, main=True,
                          required=True),
                    Param("title", "str", "The tile's title."),
                    Param("ext", "str", "Its type, e.g. flac. Default: told from its "
                          "first bytes."),
                    Param("base_revision", "int", "Refuse (409) unless the set is at this "
                          "revision.")),
            ui="—"),
    Command("sets.replace-file", "Give one tile of a hosted set a new audio file, keeping "
            "every other setting of the tile.", "PUT",
            "/api/sets/{set_id}/tiles/{tile}/file",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("tile", "int", "The tile's place in the set, from 0.", where=PATH,
                          main=True, required=True),
                    Param("file", "str", "Audio file.", where=FILE, main=True,
                          required=True),
                    Param("ext", "str", "Its type, e.g. flac. Default: told from its "
                          "first bytes."),
                    Param("base_revision", "int", "Refuse (409) unless the set is at this "
                          "revision.")),
            destructive=True, ui="—"),
    Command("sets.tile-id", "Show the id an action in another hosted set names a tile by "
            "(hosted_id), giving the tile one if it has none. sets.edit's target SET_ID:PAD "
            "does this itself. The set's revision doesn't change.", "POST",
            "/api/sets/{set_id}/tiles/{tile}/id",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("tile", "int", "The tile's place in the set, from 0.", where=PATH,
                          main=True, required=True),
                    Param("base_revision", "int", "Refuse (409) unless the set is at this "
                          "revision.")),
            ui="Set editor ▸ Action ▸ Add target (a pad of another set)"),
    Command("sets.rename", "Rename a hosted set (a taken name gets a number).", "POST",
            "/api/sets/{set_id}/rename",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("name", "str", "The new name.", where=BODY, main=True,
                          required=True),
                    Param("base_revision", "int", "Refuse (409) unless the set is at this "
                          "revision.", where=BODY)),
            ui="Sets ▸ Rename"),
    Command("sets.duplicate", "Copy a hosted set into a new one (named NAME 2 unless "
            "--name says otherwise).", "POST", "/api/sets/{set_id}/duplicate",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("name", "str", "The copy's name.", where=BODY)),
            ui="Sets ▸ Duplicate"),
    Command("sets.delete", "Delete a hosted set and its media.", "DELETE",
            "/api/sets/{set_id}",
            params=(Param("set_id", "str", "Set id.", where=PATH, main=True, required=True),
                    Param("base_revision", "int", "Refuse (409) unless the set is at this "
                          "revision.")),
            destructive=True, ui="Sets ▸ Delete"),

    # --- pairing: an app such as LeadStinger asks for access, a person lets it in ----------
    Command("pair.list", "List the apps waiting for access (pairing requests): their name, "
            "host, code, who asked (address, tailnet user), expiry, and the scopes they ask "
            "for (none: full access).", "GET", "/api/pair",
            ui="The pairing banner on every page"),
    Command("pair.approve", "Let an app in: approve its pairing request. Check first that "
            "the code is the one the app shows. Its next poll collects its own client token.",
            "POST", "/api/pair/{pair_id}/approve",
            params=(Param("pair_id", "str", "Request id (from pair.list).", where=PATH,
                          main=True, required=True),),
            destructive=True, ui="Allow on the pairing banner"),
    Command("pair.deny", "Turn down an app's pairing request.", "POST",
            "/api/pair/{pair_id}/deny",
            params=(Param("pair_id", "str", "Request id (from pair.list).", where=PATH,
                          main=True, required=True),),
            destructive=True, ui="Deny on the pairing banner"),

    # --- connected apps (paired clients) ------------------------------------------------------
    Command("clients.list", "List the connected apps: name, host, what each may do (its "
            "scopes, or full access), who paired them (address, tailnet user), when they "
            "paired and when they were last used.", "GET", "/api/clients",
            ui="Settings ▸ Connected apps"),
    Command("clients.revoke", "Disconnect an app: revoke its client token. 'self' revokes "
            "the client token this CLI is using.", "DELETE", "/api/clients/{client_id}",
            params=(Param("client_id", "str", "Client id (from clients.list), or self.",
                          where=PATH, main=True, required=True),),
            destructive=True, ui="Revoke (Settings ▸ Connected apps)"),

    # --- settings (the web UI's per-browser preferences) -------------------------------------
    Command("settings.list", "Show the CLI settings.", None, None, mode="client",
            ui="—"),
    Command("settings.get", "Show one CLI setting.", None, None,
            params=(Param("key", "str", "Setting name.", where=CLIENT, main=True,
                          required=True),),
            mode="client", ui="—"),
    Command("settings.set", "Change a CLI setting (empty value clears it).", None, None,
            params=(Param("key", "str", "Setting name.", where=CLIENT, main=True,
                          required=True),
                    Param("value", "str", "New value (omit to clear).", where=CLIENT,
                          default="", main=True)),
            mode="client", destructive=True,
            ui="Name field (clip bar); Subtitle languages (Settings)"),
)

BY_ID: dict[str, Command] = {c.id: c for c in COMMANDS}
SHORTCUTS: dict[str, str] = {c.shortcut: c.id for c in COMMANDS if c.shortcut}

# CLI settings, and the web UI preference each one mirrors.
SETTINGS: dict[str, str] = {
    "server": "Server URL used when --server and QC_URL are not set.",
    "token_file": "File holding the API token (instead of QC_API_TOKEN).",
    "clip_template": "Default --template for clips (the web UI's Name box, "
                     "localStorage qc_clip_template).",
    "sub_langs": "Default subtitle languages (the web UI's Subtitle languages setting, "
                 "localStorage qc_sub_langs).",
    "out_dir": "Default --out-dir for downloading finished jobs.",
    "stt_model": "Default --model for transcription (small.en or medium.en; the web UI's "
                 "Transcription model setting, localStorage qc_stt_model).",
}
# Settings of machine transcription (D-053): left out of settings.list while it's off.
TRANSCRIPTION_SETTINGS = ("stt_model",)
UI_SETTINGS: dict[str, str] = {
    "qc_clip_template": "clip_template",
    "qc_sub_langs": "sub_langs",
    "qc_stt_model": "stt_model",
}

# API routes no command covers, and why. Playback (the browser's player streams media
# from them) and presentation (artwork) have no meaning on a command line.
EXEMPT_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/api/media"): "playback: raw media stream for the player",
    ("GET", "/api/media/keyframe"): "playback: seek alignment for the player",
    ("GET", "/api/media/transcode"): "playback: live transcode for the player",
    ("GET", "/api/media/hls"): "playback: HLS playlist for the player",
    ("GET", "/api/media/hls/{token}/{name}"): "playback: HLS segments for the player",
    ("GET", "/api/media/s/{token}/{name}"): "playback: the signed link a player opens "
                                            "(media.link makes it)",
    ("GET", "/api/clips/stream/{clip_path}"): "playback: inline clip stream "
                                              "(clips.download saves the same file)",
    ("GET", "/api/jellyfin/image/{item_id}"): "presentation: a poster for the browser "
                                              "(jellyfin.lookup names the image)",
    # Pairing: the app's side. A person answers with pair.approve / pair.deny.
    ("POST", "/api/pair"): "the app's side of pairing: LeadStinger asks for access",
    ("GET", "/api/pair/{pair_id}"): "the app's side of pairing: LeadStinger polls its own "
                                    "request with that request's poll secret",
    # Play targets: the target's side. A person sends with play.send.
    ("GET", "/api/play/receive"): "the play target's side: a paired TV app long-polls for "
                                  "lines to play (play.send sends one)",
    ("POST", "/api/play/receive/{request_id}"): "the play target's side: it reports what it "
                                                "did with a line (play.send prints it)",
    ("GET", "/api/clients/check"): "the nginx password gate asks whether a client token is "
                                   "current (clients.list shows the clients)",
}
# Web UI preferences with no CLI meaning.
EXEMPT_UI_SETTINGS: dict[str, str] = {
    "qcYtPlayer": "playback: chooses the YouTube player in the browser",
    "qc_theme": "presentation: light or dark appearance in the browser",
    "qc_sub_size": "presentation: subtitle size on the video in the browser",
    "qc_sub_bg": "presentation: solid background behind the video's subtitles in the browser",
    "qc_stt_open": "presentation: whether the machine transcript bar is open in the browser",
}


def route_key(method: str, path: str) -> tuple[str, str]:
    """Normalise a route for comparison: FastAPI's ``{x:path}`` becomes ``{x}``."""
    import re

    return method.upper(), re.sub(r"\{(\w+):\w+\}", r"{\1}", path)


def render_markdown() -> str:
    """The generated half of docs/CLI.md: one table per area. Machine transcription's
    commands and parameters are marked ², since they exist only where it is on (D-053)."""
    out: list[str] = []
    area = None
    for c in COMMANDS:
        if c.area != area:
            area = c.area
            out += ["", f"## {area}", "",
                    "| Command | What it does | Arguments | API | Web UI |",
                    "|---|---|---|---|---|"]
        name = f"`{c.id}`" + (f" (`{c.shortcut}`)" if c.shortcut else "")
        if c.transcription:
            name += " ²"
        if c.destructive:
            name += " ⚠"
        args = []
        for p in c.params:
            label = p.name.upper() if p.main else "--" + p.name.replace("_", "-")
            if p.local_only:
                label += "¹"
            if p.transcription:
                label += "²"
            args.append(f"`{label}`")
        api = f"`{c.method} {c.path}`" if c.method else f"({c.mode})"
        if c.mode == "both":
            api += " · local"
        out.append(f"| {name} | {c.summary} | {' '.join(args)} | {api} | {c.ui} |")
    out += ["", "⚠ destructive: refused with `--safe`. ¹ local mode only. ² machine "
            "transcription: only where whisper-cli and a model are installed, see "
            "[TRANSCRIPTION.md](TRANSCRIPTION.md).", ""]
    return "\n".join(out)


if __name__ == "__main__":  # python -m quipclipper.commands > docs/CLI.md
    from pathlib import Path as _Path

    _head = _Path(__file__).resolve().parents[2] / "docs" / "CLI.head.md"
    print(_head.read_text() + render_markdown(), end="")
