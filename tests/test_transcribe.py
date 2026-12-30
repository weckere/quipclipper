"""Machine transcription (M21): ranges, whisper output, merging, the store, sidecars,
and a run against a fake whisper-cli."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from quipclipper import transcribe as tr
from quipclipper.idle import lower_priority
from quipclipper.models import Cue, Match
from quipclipper.search import search
from quipclipper.subtitles import find_sidecar, is_machine_sidecar, load_subtitles

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def real(*spans):
    return [Cue(i, s, e, t) for i, (s, e, t) in enumerate(spans)]


def machine(*spans):
    return [Cue(i, s, e, t, source=tr.MACHINE) for i, (s, e, t) in enumerate(spans)]


# --- ranges ---------------------------------------------------------------------------

def test_union_and_subtract():
    assert tr.union([(5, 6), (0, 2), (1, 3)]) == [(0, 3), (5, 6)]
    assert tr.union([(0, 1), (1.04, 2)], join=0.05) == [(0, 2)]
    assert tr.subtract([(0, 10)], [(2, 4), (6, 7)]) == [(0, 2), (4, 6), (7, 10)]
    assert tr.subtract([(0, 10)], [(0, 10)]) == []
    assert tr.subtract([(0, 10)], [(0.2, 10)]) == []  # a 0.2 s sliver isn't worth a run


def test_find_gaps_ignores_machine_lines_and_short_gaps():
    cues = real((5, 8, "a"), (9, 10, "b"), (20, 22, "c")) + machine((11, 19, "sung"))
    assert tr.find_gaps(cues, 30) == [(0, 5), (10, 20), (22, 30)]
    assert tr.find_gaps([], 12) == [(0, 12)]


def test_chunks_fold_a_short_tail():
    assert tr.chunks(0, 400, 180) == [(0, 180), (180, 400)]
    assert tr.chunks(0, 100, 180) == [(0, 100)]
    assert tr.chunks(0, 580, 180) == [(0, 180), (180, 360), (360, 580)]


def test_plan_ranges_skips_done_unless_redo():
    cues = real((10, 12, "a"))
    assert tr.plan_ranges("range", real=cues, duration=60, done=[(0, 5)], start=2, end=8) == [(5, 8)]
    assert tr.plan_ranges("range", real=cues, duration=60, done=[(0, 5)], start=2, end=8,
                          redo=True) == [(2, 8)]
    assert tr.plan_ranges("gaps", real=cues, duration=20, done=[]) == [(0, 10), (12, 20)]
    assert tr.plan_ranges("file", real=[], duration=20, done=[(0, 20)]) == []
    with pytest.raises(ValueError):
        tr.plan_ranges("range", real=[], duration=20, done=[], start=5, end=5)
    with pytest.raises(ValueError):
        tr.plan_ranges("everything", real=[], duration=20, done=[])


# --- whisper output -------------------------------------------------------------------

def _seg(a, b, text):
    return {"offsets": {"from": int(a * 1000), "to": int(b * 1000)}, "text": text}


def test_parse_whisper_json_offsets_and_filters():
    data = {"transcription": [
        _seg(0, 2, " (dramatic music)"),
        _seg(2, 4, " ♪ Driving way too fast ♪"),
        _seg(4, 5, " ♪ Driving way too fast ♪"),          # a repeat
        _seg(5, 6, " ♪ ♪"),                               # notes only
        _seg(6, 6.5, " ♪ Mmm ♪"),                        # a sound, not words
        _seg(6, 9, " Thanks for watching!"),              # stock outro
        _seg(9, 12, " - Cause the temperature's too high"),
        _seg(30, 31, " outside the kept range"),
    ]}
    cues = tr.parse_whisper_json(data, offset=100.0, keep=(100, 120))
    assert [(c.start, c.end, c.text) for c in cues] == [
        (102.0, 104.0, "♪ Driving way too fast ♪"),
        (109.0, 112.0, "Cause the temperature's too high"),
    ]
    assert all(c.machine and c.source == "machine" for c in cues)


def test_merge_keeps_only_what_subtitles_lack():
    subs = real((10, 13, "Why won't she be mine?"), (20, 23, "Must have been insane"))
    heard = machine(
        (10.2, 12.8, "Why won't she be mine"),         # under a subtitle: dropped
        (14, 17, "I'm a one-track lover"),             # in a gap: kept
        (19.5, 23.5, "Must have been insane"),         # mostly covered: dropped
        (24, 26, "Driving way too fast"),              # gap: kept
    )
    merged = tr.merge_cues(subs, heard)
    assert [c.text for c in merged] == ["Why won't she be mine?", "I'm a one-track lover",
                                        "Must have been insane", "Driving way too fast"]
    assert [c.index for c in merged] == [0, 1, 2, 3]
    assert [c.machine for c in merged] == [False, True, False, True]


def test_merge_drops_a_fuzzy_duplicate_beside_a_subtitle():
    subs = real((10, 12, "There's a bad atmosphere in here."))
    heard = machine((12.1, 14, "there's a bad atmosphere in here"))
    assert [c.text for c in tr.merge_cues(subs, heard)] == ["There's a bad atmosphere in here."]


def test_filter_machine_modes():
    cues = tr.merge_cues(real((0, 1, "a")), machine((5, 6, "b")))
    assert [c.text for c in tr.filter_machine(cues, "include")] == ["a", "b"]
    assert [c.text for c in tr.filter_machine(cues, "exclude")] == ["a"]
    assert [c.text for c in tr.filter_machine(cues, "only")] == ["b"]


def test_search_finds_machine_lines_and_a_real_line_wins_a_tie():
    cues = tr.merge_cues(real((0, 2, "way too fast")), machine((50, 52, "way too fast")))
    hits = search("way too fast", cues)
    assert [h.score for h in hits] == [100, 100]
    assert [h.machine for h in hits] == [False, True]
    assert isinstance(hits[1], Match) and hits[1].start == 50


# --- the store ------------------------------------------------------------------------

def test_store_add_merge_and_staleness(tmp_path):
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"x" * 10)
    store = tr.TranscriptStore(tmp_path / "transcripts")
    assert store.load(media) is None
    store.add(media, (0, 10), machine((1, 2, "one"), (5, 6, "two")), model="small.en")
    t = store.add(media, (20, 30), machine((21, 22, "three")), model="medium.en")
    assert t.ranges == [(0, 10), (20, 30)]
    assert [c.text for c in t.cues] == ["one", "two", "three"]
    assert t.models == ["small.en", "medium.en"]
    # A re-run of 0-10 replaces the lines inside it.
    t = store.add(media, (0, 10), machine((1, 2, "won")), model="medium.en")
    assert [c.text for c in t.cues] == ["won", "three"]
    assert store.load(media).summary()["covered"] == 20.0
    # Replacing the media retires the transcript.
    media.write_bytes(b"y" * 11)
    assert store.load(media) is None
    assert store.clear(media) is True and store.clear(media) is False


def test_exists_is_false_for_a_replaced_media_file(tmp_path):
    # BE-8: the listing's "auto" badge (exists) agrees with load() about staleness.
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"x" * 10)
    store = tr.TranscriptStore(tmp_path / "t")
    assert not store.exists(media) and not store.exists(media, store.names())
    store.add(media, (0, 10), machine((1, 2, "one")), model="small.en")
    assert store.exists(media) and store.exists(media, store.names())
    media.write_bytes(b"y" * 11)
    assert not store.exists(media) and not store.exists(media, store.names())
    # Transcribing the new file again brings the badge back (the stamp is read anew).
    store.add(media, (0, 10), machine((1, 2, "won")), model="small.en")
    assert store.exists(media, store.names())
    # A media file that can't be read still shows what we have, as load() does.
    media.unlink()
    assert store.exists(media, store.names()) and store.load(media) is not None


def test_names_reads_each_store_file_once_per_change(tmp_path, monkeypatch):
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"x")
    store = tr.TranscriptStore(tmp_path / "t")
    store.add(media, (0, 10), machine((1, 2, "one")), model="small.en")
    reads = []
    real_read = tr._read_head
    monkeypatch.setattr(tr, "_read_head", lambda f: reads.append(f.name) or real_read(f))
    store.names(), store.names(), store.exists(media)
    assert len(reads) == 1
    # The orphan check shares that read (BE-7: it parsed every store file per page view).
    store.orphans(), store.orphans([tmp_path])
    assert len(reads) == 1
    store.clear(media)
    assert store.names() == {} and not store.exists(media)


def _orphan_store(tmp_path):
    root = tmp_path / "lib"
    (root / "show").mkdir(parents=True)
    keep, gone, changed = (root / "show" / n for n in ("keep.mkv", "gone.mkv", "changed.mkv"))
    for f in (keep, gone, changed):
        f.write_bytes(b"x")
    store = tr.TranscriptStore(tmp_path / "t")
    for f in (keep, gone, changed):
        store.add(f, (0, 10), machine((1, 2, f.stem)), model="small.en")
    gone.unlink()
    changed.write_bytes(b"yy")
    return root, store, keep, gone, changed


def test_orphans_lists_transcripts_of_deleted_media_and_clean_removes_them(tmp_path):
    root, store, keep, gone, changed = _orphan_store(tmp_path)
    (store.dir / "junk.json").write_text("{not json")
    old = {"version": 0, "path": str(keep)}
    (store.dir / ("0" * 64 + ".json")).write_text(json.dumps(old))
    newer = {"version": tr.STORE_VERSION + 1, "path": "/x"}
    (store.dir / ("1" * 64 + ".json")).write_text(json.dumps(newer))
    leftover = store.dir / "abc.tmp"
    leftover.write_text("partial")
    os.utime(leftover, (1, 1))
    (store.dir / "fresh.tmp").write_text("a save in progress")
    found = {(o.path, o.reason) for o in store.orphans([root])}
    assert found == {(str(gone), tr.GONE), (None, tr.UNREADABLE), (str(keep), tr.UNREADABLE),
                     (None, tr.PARTIAL)}
    assert (str(changed), tr.STALE) in {(o.path, o.reason) for o in store.orphans([root], stale=True)}
    # Listing deletes nothing; cleaning deletes exactly what was listed.
    assert store.load(gone) is not None
    removed = store.clean([root])
    assert {o.reason for o in removed} == {tr.GONE, tr.UNREADABLE, tr.PARTIAL}
    assert store.orphans([root]) == []
    assert store.load(gone) is None and store.load(keep) is not None
    assert (store.dir / "fresh.tmp").exists() and (store.dir / ("1" * 64 + ".json")).exists()
    # The replaced file's transcript stays unless asked for (a remux keeps nothing useful
    # either, but that's the user's call).
    assert store.exists(changed) is False and len(store.names()) == 3
    assert [o.path for o in store.clean([root], stale=True)] == [str(changed)]


def test_orphans_never_counts_media_on_an_absent_disk_as_gone(tmp_path):
    root, store, keep, gone, changed = _orphan_store(tmp_path)
    elsewhere = tmp_path / "unmounted"
    elsewhere.mkdir()  # an unmounted disk's mount point: there, but empty
    ghost = elsewhere / "film.mkv"
    ghost.write_bytes(b"x")
    store.add(ghost, (0, 5), machine((1, 2, "hi")), model="small.en")
    ghost.unlink()
    assert {o.path for o in store.orphans([root, elsewhere])} == {str(gone)}
    # Under no root at all (the configuration changed): not ours to judge.
    assert {o.path for o in store.orphans([elsewhere])} == set()
    # Without roots (the CLI's own store): gone only where its folder is still there and
    # not empty (an empty folder may be an unmounted disk's mount point: CL-1).
    shutil.rmtree(root / "show")
    assert store.orphans() == [] and store.clean() == []
    (elsewhere / "other.mkv").write_bytes(b"x")
    assert {o.path for o in store.orphans()} == {str(ghost)}


def test_orphans_never_counts_a_disk_mounted_inside_a_root_as_gone(tmp_path):
    # BE-2: the root is there and full, but a second disk mounted inside it isn't.
    root, store, keep, gone, changed = _orphan_store(tmp_path)
    disk2 = root / "disk2"
    (disk2 / "Show").mkdir(parents=True)
    ep = disk2 / "Show" / "ep1.mkv"
    ep.write_bytes(b"x")
    store.add(ep, (0, 5), machine((1, 2, "hi")), model="small.en")
    shutil.rmtree(disk2 / "Show")  # unmounted: an empty mount point is all that's left
    assert {o.path for o in store.orphans([root])} == {str(gone)}
    # A deleted season folder in a folder that still has others is gone.
    (disk2 / "Other").mkdir()
    assert {o.path for o in store.orphans([root])} == {str(gone), str(ep)}


def test_orphans_skip_folders_and_media_they_cannot_look_at(tmp_path):
    # BE-8: a folder named like a store file isn't one, and a clean doesn't stop at it.
    root, store, keep, gone, changed = _orphan_store(tmp_path)
    (store.dir / ("2" * 64 + ".json")).mkdir()
    (store.dir / "old.tmp").mkdir()
    os.utime(store.dir / "old.tmp", (1, 1))
    assert {o.path for o in store.orphans([root])} == {str(gone)}
    assert [o.path for o in store.clean([root])] == [str(gone)]
    if os.geteuid() != 0:  # root reads anything
        locked = root / "locked"
        locked.mkdir()
        film = locked / "film.mkv"
        film.write_bytes(b"x")
        store.add(film, (0, 5), machine((1, 2, "hi")), model="small.en")
        locked.chmod(0)
        try:
            assert store.orphans([root]) == []  # can't tell: not an orphan, and no error
        finally:
            locked.chmod(0o755)


def test_clean_keeps_a_transcript_saved_after_the_listing(tmp_path, monkeypatch):
    root, store, keep, gone, changed = _orphan_store(tmp_path)
    listed = store.orphans([root])
    gone.write_bytes(b"x")  # the file is back, and transcribed again, before the delete
    store.add(gone, (0, 10), machine((1, 2, "back")), model="small.en")
    monkeypatch.setattr(store, "orphans", lambda roots=None, stale=False: listed)
    assert store.clean([root]) == [] and store.load(gone) is not None


# --- sidecars --------------------------------------------------------------------------

def test_machine_sidecar_name_and_recognition(tmp_path):
    media = tmp_path / "S01E06 The Creeping Moss.mkv"
    media.write_bytes(b"")
    assert tr.machine_sidecar_path(media).name == "S01E06 The Creeping Moss.en.whisper.srt"
    assert is_machine_sidecar("x.en.whisper.srt") and not is_machine_sidecar("x.en.srt")
    # The plain sidecar of a file whose stem ends in "Whisper" is not machine-made.
    assert not is_machine_sidecar("The.Whisper.srt", "The.Whisper")
    assert is_machine_sidecar("The.Whisper.en.whisper.srt", "The.Whisper")


def test_machine_sidecar_is_never_the_files_subtitles(tmp_path):
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"")
    side = tr.write_sidecar(media, machine((1, 2.5, "Driving way too fast")))
    assert side.name == "ep.en.whisper.srt"
    assert find_sidecar(media) is None  # a machine sidecar alone is no subtitle file
    (tmp_path / "ep.en.srt").write_text("1\n00:00:05,000 --> 00:00:06,000\nhello\n")
    assert find_sidecar(media).name == "ep.en.srt"
    assert [c.text for c in load_subtitles(side)] == ["Driving way too fast"]
    got = tr.machine_cues(media, None)
    assert [(c.text, c.machine) for c in got] == [("Driving way too fast", True)]


def test_machine_cues_dedupes_store_and_library_copy(tmp_path):
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"")
    store = tr.TranscriptStore(tmp_path / "t")
    store.add(media, (0, 10), machine((1, 2, "way too fast")), model="small.en")
    tr.write_sidecar(media, store.load(media).cues)
    assert [c.text for c in tr.machine_cues(media, store)] == ["way too fast"]
    assert tr.machine_cues(media, store, library=False)[0].machine
    assert tr.machine_cues(media, store, stored=False)[0].text == "way too fast"


def test_write_sidecar_refuses_an_empty_transcript(tmp_path):
    with pytest.raises(ValueError):
        tr.write_sidecar(tmp_path / "a.mkv", [])


def test_cues_to_srt():
    srt = tr.cues_to_srt(machine((61.5, 63.25, "hi")))
    assert srt == "1\n00:01:01,500 --> 00:01:03,250\nhi\n"


# --- configuration and argv -------------------------------------------------------------

def test_config_from_env_caps_threads_and_names_models():
    cfg = tr.WhisperConfig.from_env({
        "QC_WHISPER_MODELS": "small.en=/m/ggml-small.en.bin,medium.en=/m/ggml-medium.en.bin",
        "QC_WHISPER_MODEL": "medium.en", "QC_WHISPER_THREADS": "6"})
    assert cfg.threads == 3  # never more than MAX_THREADS
    assert cfg.default_model == "medium.en"
    assert cfg.model_path("small.en") == "/m/ggml-small.en.bin"
    with pytest.raises(ValueError):
        cfg.model_path("large-v3")
    one = tr.WhisperConfig.from_env({"QC_WHISPER_MODEL": "/m/ggml-small.en.bin"})
    assert one.models == {"small.en": "/m/ggml-small.en.bin"} and one.default_model == "small.en"
    assert tr.WhisperConfig.from_env({}).threads == 2


def test_whisper_argv_and_idle_wrapper():
    cfg = tr.WhisperConfig(binary="whisper-cli", models={"small.en": "/m.bin"}, threads=9,
                           vad_model="/vad.bin")
    argv = tr.whisper_argv(cfg, "/m.bin", "/a.wav", "/out", prompt="Dagless", vad=True)
    assert argv[argv.index("-t") + 1] == "3"
    assert ["-oj", "-of", "/out"] == argv[argv.index("-oj"):argv.index("-oj") + 3]
    assert "--vad" in argv and "--prompt" in argv
    assert tr.idle_argv(["x"]) == [sys.executable, "-m", "quipclipper.idle", "x"]


def test_extract_argv_is_an_anchored_16k_wav():
    argv = tr.extract_argv("/in.mkv", "/a.wav", start=353.0, duration=40, audio=1,
                           src_rate=48000)
    assert argv[argv.index("-ss") + 1] == "349.000000"  # the anchor, as the waveform seeks
    assert "atrim=start_sample=192000" in argv[argv.index("-af") + 1]
    assert argv[-6:] == ["-f", "wav", "-acodec", "pcm_s16le", "-y", "/a.wav"]
    assert "0:a:1" in argv and "-ar" not in argv
    assert argv[argv.index("-af") + 1].endswith(",aresample=16000")


@needs_ffmpeg
def test_extract_lands_on_the_second_asked_for(tmp_path):
    """An anchored extraction of AC3 in Matroska starts where it should. With -ar after the
    chain's aresample=first_pts=0 it started seconds late (M21, live on Darkplace S01E06)."""
    mkv = tmp_path / "burst.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "aevalsrc='if(between(t,52,53),0.5*sin(2*PI*440*t),0)':s=48000:d=70",
                    "-c:a", "ac3", "-y", str(mkv)], check=True)
    wav = tmp_path / "a.wav"
    subprocess.run(tr.extract_argv(mkv, wav, start=51.0, duration=6, src_rate=48000), check=True)
    out = subprocess.run(["ffmpeg", "-v", "info", "-i", str(wav), "-af",
                          "silencedetect=n=-40dB:d=0.3", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    import re as _re
    first = float(_re.search(r"silence_end: ([0-9.]+)", out).group(1))
    assert abs(first - 1.0) < 0.05, out


@pytest.mark.skipif(not hasattr(os, "SCHED_IDLE"), reason="Linux scheduling only")
def test_idle_launcher_sets_idle_scheduling():
    out = subprocess.run(
        [sys.executable, "-m", "quipclipper.idle", sys.executable, "-c",
         "import os; print(os.sched_getscheduler(0) == os.SCHED_IDLE, os.nice(0))"],
        capture_output=True, text=True, env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        check=True)
    assert out.stdout.split() == ["True", "19"]


def test_idle_env_carries_the_import_path(monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    env = tr.idle_env()
    out = subprocess.run(tr.idle_argv([sys.executable, "-c", "import quipclipper.transcribe"]),
                         env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


def test_lower_priority_reports_what_it_did():
    code = "from quipclipper.idle import lower_priority; print(','.join(lower_priority()))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, check=True)
    assert "nice19" in out.stdout


# --- a whole run with a fake whisper-cli ----------------------------------------------------

FAKE_WHISPER = textwrap.dedent('''\
    #!{python}
    import json, os, sys, wave
    a = sys.argv[1:]
    out = a[a.index("-of") + 1]
    wav = a[a.index("-f") + 1]
    with wave.open(wav) as w:
        secs = w.getnframes() / w.getframerate()
        rate = w.getframerate()
    log = os.environ.get("FAKE_WHISPER_LOG")
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps({{"argv": a, "secs": secs, "rate": rate, "nice": os.nice(0)}}) + "\\n")
    segs = [{{"offsets": {{"from": 2500, "to": 4000}}, "text": " ♪ Driving way too fast ♪"}},
            {{"offsets": {{"from": 4000, "to": 5000}}, "text": " [Music]"}}]
    json.dump({{"transcription": segs}}, open(out + ".json", "w"))
''')


@pytest.fixture
def fake_whisper(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "whisper-cli"
    exe.write_text(FAKE_WHISPER.format(python=sys.executable))
    exe.chmod(0o755)
    log = tmp_path / "whisper.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_WHISPER_LOG", str(log))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    model = tmp_path / "ggml-small.en.bin"
    model.write_bytes(b"model")
    return tr.WhisperConfig(models={"small.en": str(model)}), log


def _tone(path: Path, seconds: float = 12.0) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={seconds}", "-ar", "48000", "-y", str(path)],
                   check=True)
    return path


@needs_ffmpeg
def test_run_transcribes_in_chunks_and_saves_each(tmp_path, fake_whisper, monkeypatch):
    cfg, log = fake_whisper
    media = _tone(tmp_path / "song.flac", 12.0)
    store = tr.TranscriptStore(tmp_path / "store")
    monkeypatch.setattr(tr, "CHUNK", 4.0)
    seen = []
    t = tr.run(store, media, [(1.0, 9.0)], cfg=cfg, duration=12.0,
               progress=lambda d, n: seen.append((round(d, 1), round(n, 1))))
    assert seen == [(0.0, 8.0), (4.0, 8.0), (8.0, 8.0)]
    assert t.ranges == [(1.0, 9.0)]
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(calls) == 2
    assert all(c["rate"] == 16000 for c in calls)
    assert all(c["argv"][c["argv"].index("-t") + 1] == "2" for c in calls)
    assert all(c["nice"] == 19 for c in calls)  # whisper ran at idle priority
    # Chunk 1 decodes from 0 (1 s - 2 s of context, floored at 0): its line lands at 2.5 s;
    # chunk 2 decodes from 3 s: its line, at 3 + 2.5 = 5.5 s, is inside 5-9 and stays.
    assert [(c.start, c.text) for c in t.cues] == [(2.5, "♪ Driving way too fast ♪"),
                                                    (5.5, "♪ Driving way too fast ♪")]


@needs_ffmpeg
def test_run_cancel_keeps_finished_chunks(tmp_path, fake_whisper, monkeypatch):
    cfg, _ = fake_whisper
    media = _tone(tmp_path / "song.flac", 12.0)
    store = tr.TranscriptStore(tmp_path / "store")
    monkeypatch.setattr(tr, "CHUNK", 4.0)
    calls = []

    def progress(done, total):
        calls.append(done)

    with pytest.raises(tr.Cancelled):
        tr.run(store, media, [(1.0, 9.0)], cfg=cfg, duration=12.0, progress=progress,
               cancelled=lambda: len(calls) >= 2)
    assert store.load(media).ranges == [(1.0, 5.0)]


def test_run_refuses_an_unknown_model(tmp_path):
    cfg = tr.WhisperConfig(models={"small.en": "/m.bin"})
    with pytest.raises(ValueError):
        tr.run(tr.TranscriptStore(tmp_path), tmp_path / "x.mkv", [(0, 1)], cfg=cfg,
               model="large")


def test_cues_to_vtt():
    assert tr.cues_to_vtt(machine((1, 2, "hi"))) == "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhi\n"


def test_clean_text_drops_subtitle_markup_whisper_learnt():
    assert tr.clean_text(" <i>Cause the temperature's too high</i>") == "Cause the temperature's too high"


def test_vad_only_for_whole_files():
    assert tr.use_vad("file") and not tr.use_vad("gaps") and not tr.use_vad("range")
    # Range and gaps runs (songs) take a second look at their holes; a whole file has VAD.
    assert tr.use_second_look("gaps") and tr.use_second_look("range") and not tr.use_second_look("file")


def test_jellyfins_numbered_copy_is_machine_too(tmp_path):
    # Jellyfin names a second save <stem>.en.whisper.0.srt (M22 Phase 3 review): picked as
    # the file's subtitles, its machine lines would have passed for dialogue.
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"")
    second = tmp_path / "ep.en.whisper.0.srt"
    second.write_text("1\n00:00:01,000 --> 00:00:02,000\nheard\n")
    assert is_machine_sidecar(second.name, "ep") and is_machine_sidecar(second.name)
    assert not is_machine_sidecar("ep.0.srt", "ep") and not is_machine_sidecar("Whisper.2.srt")
    assert find_sidecar(media) is None
    assert tr.find_machine_sidecars(media) == [second]
    assert [c.text for c in tr.machine_cues(media, None)] == ["heard"]


# --- release review (t-m21-review) ------------------------------------------------------

def test_machine_sidecars_are_only_the_files_own(tmp_path):
    # Show.Part2's copy is not Show's: reading or removing it as Show's was wrong (BE-1).
    show = tmp_path / "Show.mkv"
    show.write_bytes(b"")
    (tmp_path / "Show.Part2.mkv").write_bytes(b"")
    (tmp_path / "Show.Part2.en.whisper.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nx\n")
    (tmp_path / "Show.de.whisper.srt").mkdir()  # not a file
    assert tr.find_machine_sidecars(show) == []
    own = tr.write_sidecar(show, machine((1, 2, "mine")))
    assert tr.find_machine_sidecars(show) == [own]
    assert [c.text for c in tr.machine_cues(show, None)] == ["mine"]


def test_a_range_past_any_file_is_refused():
    # An unknown duration used to let end=1e300 through to chunks() (BE-2).
    with pytest.raises(ValueError):
        tr.plan_ranges("range", real=[], duration=None, done=[], start=0, end=1e300)
    assert tr.plan_ranges("range", real=[], duration=None, done=[], start=0, end=60) == [(0, 60)]


def test_outro_lines_go_but_dialogue_mentioning_them_stays():
    for line in ("Thanks for watching!", "Bye. Thanks for watching.",
                 "Subtitles by the Amara.org community", "Please subscribe to my channel"):
        assert tr.is_hallucination(line), line
    for line in ("It was translated by my mother", "We're watching the kids tonight"):
        assert not tr.is_hallucination(line), line


def test_write_sidecar_leaves_the_process_umask_alone(tmp_path, monkeypatch):
    # os.umask() changes it for every thread of the server while it's read (EN-6).
    def no(*_):
        raise AssertionError("os.umask called")
    old = os.umask(0o027)
    try:
        monkeypatch.setattr(os, "umask", no)
        side = tr.write_sidecar(tmp_path / "a.mkv", machine((1, 2, "hi")))
    finally:
        monkeypatch.undo()
        os.umask(old)
    assert side.stat().st_mode & 0o777 == 0o640


def test_run_kills_the_child_when_the_caller_stops_waiting(tmp_path):
    # Ctrl-C: the child is in its own session, so only _run can stop it (EN-1).
    pidfile = tmp_path / "pid"
    child = [sys.executable, "-c",
             f"import os, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); "
             "time.sleep(60)"]

    def interrupt():
        if pidfile.exists() and pidfile.read_text():
            raise KeyboardInterrupt
        return False

    with pytest.raises(KeyboardInterrupt):
        tr._run(child, cancelled=interrupt, timeout=30)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


def test_run_does_not_import_from_the_callers_directory(tmp_path, monkeypatch):
    # python -m puts the working directory first on the import path (EN-2).
    (tmp_path / "platform.py").write_text(
        f"open({str(tmp_path / 'pwned')!r}, 'w').write('x')\nfrom os import *\n")
    monkeypatch.chdir(tmp_path)
    tr._run([sys.executable, "-c", "pass"], cancelled=None, timeout=30)
    assert not (tmp_path / "pwned").exists()


def test_waiting_for_the_store_can_be_cancelled(tmp_path):
    # A web job queued behind a CLI run on the same state dir must still stop (EN-8).
    fcntl = pytest.importorskip("fcntl")
    store = tr.TranscriptStore(tmp_path)
    tmp_path.mkdir(exist_ok=True)
    with open(tmp_path / ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(tr.Cancelled):
            with store.exclusive(lambda: True):
                pass


def test_idle_launcher_refuses_to_run_at_full_priority(monkeypatch):
    # If no CPU step took effect, the command isn't run at all (EN-5).
    from quipclipper import idle

    monkeypatch.setattr(idle, "lower_priority", lambda: ["io_idle"])
    monkeypatch.setattr(idle.os, "execvp", lambda *a: pytest.fail("ran the command"))
    with pytest.raises(SystemExit) as exc:
        idle.main(["true"])
    assert "priority" in str(exc.value)


# --- the second look -------------------------------------------------------------------

def test_holes_skip_subtitle_lines_and_short_stretches():
    cues = machine((10, 12, "a"), (20, 22, "b"))
    assert tr.holes(cues, (8, 40)) == [(12, 20), (22, 40)]
    assert tr.holes(cues, (8, 40), skip=[(25, 40)]) == [(12, 20)]
    assert tr.holes(machine((1, 5, "a"), (7, 9, "b")), (0, 9)) == []  # 2 s and 1 s: too short


def test_a_second_look_repeating_the_line_before_adds_nothing():
    before = machine((392.2, 398.1, "And I knew our loving was too hot to last"))
    assert tr._is_repeat(machine((397.6, 399.6, "Last"))[0], before)
    assert tr._is_repeat(machine((397.0, 399.0, "was too hot to last"))[0], before)
    assert not tr._is_repeat(machine((399.0, 402.0, "She's smooth like ice"))[0], before)
    assert not tr._is_repeat(machine((366.2, 370.2, "I'm a one-track lover"))[0],
                             machine((364.7, 366.7, "Still won't can only dream")))
    # More than a neighbour says is new, even when it holds the neighbour's words.
    assert not tr._is_repeat(machine((368.4, 372.4, "I'm a one track lover, down a two way lane"))[0],
                             machine((373.0, 375.0, "Two-way lane")))


def test_look_windows_share_one_whisper_window_and_keep_a_budget():
    span = (0.0, 300.0)
    # Two holes 10 s apart share a window; one far off gets its own. A window starts just
    # before its hole: one that starts inside the line before hears only that line.
    got = tr.look_windows([(20, 26), (36, 40), (100, 106)], span, budget=300)
    assert got == [((19.5, 43), [(20, 26), (36, 40)]), ((99.5, 109), [(100, 106)])]
    # A hole longer than a window is heard a window at a time.
    long = tr.look_windows([(50, 100)], span, budget=300)
    assert [w for w, _ in long] == [(49.5, 77.5), (74, 102), (98.5, 103)]
    assert all(we - ws <= tr.LOOK_SPAN for (ws, we), _ in long)
    # The budget stops it: no more than that much audio again.
    assert len(tr.look_windows([(50, 100)], span, budget=30)) == 1
    # A window never reaches outside the range.
    assert tr.look_windows([(0.2, 6)], (0, 8), budget=30) == [((0, 8), [(0.2, 6)])]


SEQ_WHISPER = textwrap.dedent('''\
    #!{python}
    import json, os, sys
    a = sys.argv[1:]
    out = a[a.index("-of") + 1]
    seq = os.environ["FAKE_WHISPER_SEQ"]
    calls = json.load(open(seq))
    segs = calls.pop(0) if len(calls) > 1 else calls[0]
    json.dump(calls, open(seq, "w"))
    with open(seq + ".log", "a") as fh:
        fh.write(a[a.index("-f") + 1] + "\\n")
    json.dump({{"transcription": [{{"offsets": {{"from": s * 1000, "to": e * 1000}}, "text": t}}
                                  for s, e, t in segs]}}, open(out + ".json", "w"))
''')


@pytest.fixture
def seq_whisper(tmp_path, monkeypatch):
    exe = tmp_path / "whisper-cli"
    exe.write_text(SEQ_WHISPER.format(python=sys.executable))
    exe.chmod(0o755)
    model = tmp_path / "ggml-small.en.bin"
    model.write_bytes(b"model")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    seq = tmp_path / "seq.json"
    monkeypatch.setenv("FAKE_WHISPER_SEQ", str(seq))

    def calls(*runs):
        seq.write_text(json.dumps(list(runs)))
        Path(str(seq) + ".log").unlink(missing_ok=True)
        return seq

    return tr.WhisperConfig(binary=str(exe), models={"small.en": str(model)}), calls


def _tone_then_silence(path: Path, tone: float, total: float) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    f"sine=frequency=440:duration={tone},apad=whole_dur={total}",
                    "-ar", "48000", "-y", str(path)], check=True)
    return path


@needs_ffmpeg
def test_second_look_hears_a_line_the_first_pass_dropped(tmp_path, seq_whisper):
    cfg, calls = seq_whisper
    media = _tone(tmp_path / "song.flac", 20.0)
    # The first pass (decoded 0-20) hears one line at 2.5-4 s and drops the rest; the
    # hole 4-20 is heard on its own (decoded from 3.5 s), and says a line at 3.5 + 1 = 4.5 s
    # plus the line the first pass had (a repeat, dropped).
    seq = calls([[2.5, 4.0, " Driving way too fast"]],
                [[0.0, 0.5, " Driving way too fast"], [1.0, 3.5, " I'm a one-track lover"]])
    got = tr.transcribe_range(media, 0.0, 20.0, cfg=cfg, second_look=True, media_duration=20)
    assert [(c.start, c.end, c.text) for c in got] == [
        (2.5, 4.0, "Driving way too fast"), (4.5, 7.0, "I'm a one-track lover")]
    assert all(c.machine for c in got)
    assert len(Path(str(seq) + ".log").read_text().splitlines()) == 2
    # Without it, one pass only.
    seq = calls([[2.5, 4.0, " Driving way too fast"]])
    got = tr.transcribe_range(media, 0.0, 20.0, cfg=cfg, media_duration=20)
    assert [c.text for c in got] == ["Driving way too fast"]


@needs_ffmpeg
def test_second_look_skips_quiet_holes_and_subtitle_lines(tmp_path, seq_whisper):
    cfg, calls = seq_whisper
    media = _tone_then_silence(tmp_path / "ep.flac", 9.0, 30.0)
    seq = calls([[1.0, 4.0, " one"], [4.0, 8.5, " two"]], [[1.0, 2.0, " never"]])
    got = tr.transcribe_range(media, 0.0, 30.0, cfg=cfg, second_look=True, media_duration=30)
    assert [c.text for c in got] == ["one", "two"]  # 8.5-30 is silence: no second run
    assert len(Path(str(seq) + ".log").read_text().splitlines()) == 1
    # A loud hole that a subtitle line covers isn't heard again either.
    media = _tone(tmp_path / "song.flac", 20.0)
    seq = calls([[1.0, 4.0, " one"]], [[1.0, 2.0, " never"]])
    got = tr.transcribe_range(media, 0.0, 20.0, cfg=cfg, second_look=True, media_duration=20,
                              skip=[(3.5, 20.0)])
    assert [c.text for c in got] == ["one"]
    assert len(Path(str(seq) + ".log").read_text().splitlines()) == 1


@needs_ffmpeg
def test_quiet_start_finds_the_breath_between_lines(tmp_path):
    wav = tmp_path / "a.wav"
    # 2 s of tone, 0.3 s of silence, then tone again.
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:duration=2,apad=pad_dur=0.3[a];"
                    "sine=frequency=440:duration=2[b];[a][b]concat=n=2:v=0:a=1",
                    "-ar", "16000", "-ac", "1", "-y", str(wav)], check=True)
    assert tr.quiet_start(wav, 1.5, 3.5) == pytest.approx(2.0, abs=0.11)
    assert tr.quiet_start(wav, 5.0, 6.0) == 5.0  # past the end: nothing to measure
    assert tr._loud_seconds(wav, 0, 4.3) == pytest.approx(4.0, abs=0.15)


# --- chunk seams (EN-7) ------------------------------------------------------------------

def test_a_line_heard_by_both_chunks_at_a_seam_is_kept_once():
    # The podcast case: chunk 0-180 kept its version (midpoint 179.95), chunk 180-360 its
    # own (midpoint 180.25). The longer one stays.
    a = machine((170.0, 176.0, "Something before"),
                (178.10, 181.79, "Actually. So those of you that aren't aware or whatever, like I'm."))
    b = machine((178.03, 182.47, "bit actually. So those of you that aren't aware or whatever, "
                 "like I'm converting the"), (183.0, 186.0, "the next line"))
    old, new = tr.seam_repeats(a, b, (180.0, 360.0))
    assert [c.text for c in old] == ["Something before"]
    assert [c.text for c in new] == [b[0].text, "the next line"]
    # The other way round: the earlier chunk had the longer version.
    old, new = tr.seam_repeats(machine((356.43, 361.79, "Well, that's where you just run "
                                        "ethernet instead and then use the balloon adapters.")),
                               machine((359.40, 362.66, "and then use the balloon adapters, you know.")),
                               (360.0, 540.0))
    assert len(old) == 1 and new == []
    # Different words at the seam are two lines; so is the same phrase far from an edge.
    old, new = tr.seam_repeats(machine((178.0, 181.0, "Hello there")),
                               machine((179.5, 182.0, "General Kenobi")), (180.0, 360.0))
    assert len(old) == 1 and len(new) == 1
    old, new = tr.seam_repeats(machine((100.0, 104.0, "say it again")),
                               machine((250.0, 254.0, "say it again")), (180.0, 360.0))
    assert len(old) == 1 and len(new) == 1


def test_a_seam_line_at_the_far_edge_of_a_short_range_is_kept_once():
    # BE-6: in a range shorter than 2 x CONTEXT a line is near both edges; the far one counts.
    old, new = tr.seam_repeats(machine((102.5, 105.5, "did you do a little digging")),
                               machine((101.0, 104.0, "did you did you do a little digging")),
                               (100.0, 103.0))
    assert old == [] and [c.text for c in new] == ["did you did you do a little digging"]


def test_the_store_keeps_a_seam_line_once_across_runs(tmp_path):
    # Two requests that meet: the second range starts where the first ended.
    media = tmp_path / "pod.mp3"
    media.write_bytes(b"x")
    store = tr.TranscriptStore(tmp_path / "t")
    store.add(media, (0, 180), machine((178.1, 181.8, "so those of you that aren't aware")),
              model="small.en")
    t = store.add(media, (180, 360), machine((178.0, 182.5, "bit so those of you that aren't "
                                              "aware converting the")), model="small.en")
    assert [c.text for c in t.cues] == ["bit so those of you that aren't aware converting the"]


@needs_ffmpeg
def test_a_second_look_that_fails_keeps_the_first_pass(tmp_path, seq_whisper, monkeypatch):
    # BE-3: a look whisper couldn't finish (a timeout at idle priority) loses nothing.
    cfg, calls = seq_whisper
    media = _tone(tmp_path / "song.flac", 20.0)
    calls([[2.5, 4.0, " Driving way too fast"]])

    def fails(*a, **k):
        raise RuntimeError("whisper-cli took over 600 s")

    monkeypatch.setattr(tr, "_second_look", fails)
    got = tr.transcribe_range(media, 0.0, 20.0, cfg=cfg, second_look=True, media_duration=20)
    assert [c.text for c in got] == ["Driving way too fast"]


def test_a_runs_second_looks_share_one_budget(tmp_path, monkeypatch):
    # BE-4: a gaps run of many short gaps hears about half of what it transcribes again, at
    # most, not up to a window per gap.
    budgets = []

    def fake_range(media, s, e, **k):
        budgets.append(k["look_budget"])
        return []

    monkeypatch.setattr(tr, "transcribe_range", fake_range)
    monkeypatch.setattr(tr.waveform, "native_rate", lambda *a: 48000)
    media = tmp_path / "ep.mkv"
    media.write_bytes(b"x")
    cfg = tr.WhisperConfig(models={"small.en": str(media)})
    gaps = [(i * 10.0, i * 10.0 + 4.5) for i in range(20)]  # 20 gaps of 4.5 s: 90 s
    tr.run(tr.TranscriptStore(tmp_path / "t"), media, gaps, cfg=cfg, second_look=True)
    assert len(budgets) == 20 and all(b is budgets[0] for b in budgets)
    assert budgets[0].left == 45.0
    windows = tr.look_windows([(100.0, 104.5)], (98.0, 106.5), budgets[0].left)
    assert windows  # a look still fits; the shared budget shrinks as looks are heard
    assert tr.LookBudget.of(4.5).left == tr.LOOK_SPAN  # one window at least


def test_first_seconds_is_what_a_run_has_heard():
    ranges = [(0.0, 10.0), (20.0, 25.0), (40.0, 50.0)]
    assert tr.first_seconds(ranges, 0) == []
    assert tr.first_seconds(ranges, 12) == [(0.0, 10.0), (20.0, 22.0)]
    assert tr.first_seconds(ranges, 25) == ranges


def test_a_command_told_to_stop_is_not_a_failed_one():
    from quipclipper import idle

    assert idle.terminated("/bin/whisper-cli", -15) and idle.terminated("whisper-cli", 143)
    assert idle.terminated("/usr/bin/ffmpeg", 255)  # it catches the signal
    assert not idle.terminated("whisper-cli", 255) and not idle.terminated("whisper-cli", -9)
    assert not idle.terminated("ffmpeg", 0) and not idle.terminated("ffmpeg", 1)
    with pytest.raises(tr.Terminated, match="python"):
        tr._run([sys.executable, "-c", "import os; os.kill(os.getpid(), 15)"],
                cancelled=None, timeout=600)
