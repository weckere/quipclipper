import json
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

import quipclipper.cli as cli
from quipclipper.models import Cue, Match
from quipclipper.subtitles import ResolvedSubtitles
from test_epub import _build_epub  # shared synthetic media-overlay EPUB

runner = CliRunner()


def mk(i: int) -> Match:
    cue = Cue(index=i, start=float(i), end=float(i) + 1, text=f"line{i}")
    return Match(score=100.0, cues=(cue,), text=f"line{i}")


def test_parse_tracks_none():
    assert cli._parse_tracks(None) is None
    assert cli._parse_tracks("") is None


def test_parse_tracks_list():
    assert cli._parse_tracks("0,2") == [0, 2]
    assert cli._parse_tracks(" 1 , 3 ") == [1, 3]


def test_parse_tracks_invalid():
    with pytest.raises(typer.BadParameter):
        cli._parse_tracks("a,b")


def test_parse_tracks_rejects_negative():
    # a:N is 0-based; a negative index would slip through to -map 0:a:-1 and
    # wrap a per-stream codec list from the end.
    with pytest.raises(typer.BadParameter):
        cli._parse_tracks("-1")
    with pytest.raises(typer.BadParameter):
        cli._parse_tracks("0,-2")


def test_select_single_candidate_autoselects(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("should not prompt for a single candidate")

    monkeypatch.setattr(cli.typer, "prompt", boom)
    cands = [mk(0)]
    assert cli._select_matches(cands) == cands


def test_select_parses_indices(monkeypatch):
    cands = [mk(0), mk(1), mk(2), mk(3)]
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "0,2")
    assert cli._select_matches(cands) == [cands[0], cands[2]]


def test_select_all(monkeypatch):
    cands = [mk(0), mk(1), mk(2)]
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "all")
    assert cli._select_matches(cands) == cands


def test_select_dedupes_preserving_order(monkeypatch):
    cands = [mk(0), mk(1), mk(2)]
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "2,1,2,1")
    assert cli._select_matches(cands) == [cands[2], cands[1]]


def test_select_out_of_range_rejected(monkeypatch):
    cands = [mk(0), mk(1)]
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: "5")
    with pytest.raises(typer.BadParameter):
        cli._select_matches(cands)


def test_select_empty_rejected(monkeypatch):
    cands = [mk(0), mk(1)]
    monkeypatch.setattr(cli.typer, "prompt", lambda *a, **k: " , ")
    with pytest.raises(typer.BadParameter):
        cli._select_matches(cands)


# --- --audio-format (full-mix WAV/FLAC) --------------------------------------

def test_clip_audio_format_rejects_bad_value(tmp_path):
    v = tmp_path / "movie.mkv"
    v.write_bytes(b"")
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "audio", "--audio-format", "mp3"])
    assert res.exit_code == 2
    assert "must be wav or flac" in res.output


def test_clip_audio_format_rejects_video(tmp_path):
    v = tmp_path / "movie.mkv"
    v.write_bytes(b"")
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--audio-format", "wav"])
    assert res.exit_code == 2
    assert "only applies to --type audio" in res.output


def test_clip_audio_format_rejects_with_split(tmp_path):
    v = tmp_path / "movie.mkv"
    v.write_bytes(b"")
    res = runner.invoke(
        cli.app,
        ["clip", "x", "-v", str(v), "-t", "audio", "--audio-format", "wav", "--split-channels"],
    )
    assert res.exit_code == 2
    assert "can't be combined with --split-channels" in res.output


def test_clip_split_groups_passes_categories(tmp_path, monkeypatch):
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cue = Cue(index=0, start=10.0, end=12.0, text="x")
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles([cue], None))
    monkeypatch.setattr(cli, "search", lambda *a, **k: [Match(100.0, (cue,), "x")])
    cap = {}
    monkeypatch.setattr(cli, "split_audio_channels",
                        lambda video, rng, **kw: (cap.update(kw), [tmp_path / "c.wav"])[1])
    res = runner.invoke(cli.app, [
        "clip", "x", "-v", str(v), "-t", "audio",
        "--split-channels", "--split-groups", "center", "--yes",
    ])
    assert res.exit_code == 0, res.output
    assert cap["categories"] == ["center"]


def test_clip_split_groups_rejects_bad_value(tmp_path):
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    res = runner.invoke(cli.app, [
        "clip", "x", "-v", str(v), "-t", "audio", "--split-channels", "--split-groups", "bogus",
    ])
    assert res.exit_code == 2
    assert "split-groups" in res.output


def test_clip_split_groups_requires_split_channels(tmp_path):
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    res = runner.invoke(cli.app, [
        "clip", "x", "-v", str(v), "-t", "audio", "--split-groups", "center",
    ])
    assert res.exit_code == 2
    assert "only applies with --split-channels" in res.output


def _stub_clip_backends(monkeypatch, tmp_path):
    """Stub resolve/search + both cut backends; return a dict of captured kwargs."""
    cue = Cue(index=0, start=10.0, end=12.0, text="x")
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles([cue], None))
    monkeypatch.setattr(cli, "search", lambda *a, **k: [Match(100.0, (cue,), "x")])
    monkeypatch.setattr(cli, "mkvmerge_available", lambda: True)
    cap = {}

    def fake_cut(video, rng, **kw):
        cap["cut_clip"] = kw
        return kw.get("out") or tmp_path / "clip.mp4"

    def fake_mkv(video, rng, **kw):
        cap["mkvmerge"] = kw
        return kw.get("out") or tmp_path / "clip.mkv"

    monkeypatch.setattr(cli, "cut_clip", fake_cut)
    monkeypatch.setattr(cli, "cut_with_mkvmerge", fake_mkv)
    return cap


def test_clip_multi_match_uniquifies_colliding_auto_names(tmp_path, monkeypatch):
    """Two chosen matches whose padded starts round to the same whole second must
    NOT resolve to the same auto-named output (which would silently clobber)."""
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    # 10.3 and 10.4 both pad (-2.0) to ~8.3/8.4 -> slug 00-00-08 for both.
    c0 = Cue(index=0, start=10.3, end=11.0, text="a")
    c1 = Cue(index=1, start=10.4, end=11.0, text="b")
    matches = [Match(100.0, (c0,), "a"), Match(100.0, (c1,), "b")]
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles([c0, c1], None))
    monkeypatch.setattr(cli, "search", lambda *a, **k: matches)
    monkeypatch.setattr(cli, "mkvmerge_available", lambda: False)
    outs = []

    def fake_cut(video, rng, **kw):
        out = kw.get("out")
        outs.append(out)
        Path(out).write_bytes(b"x")
        return out

    monkeypatch.setattr(cli, "cut_clip", fake_cut)
    res = runner.invoke(cli.app, [
        "clip", "a", "-v", str(v), "-t", "audio", "--backend", "ffmpeg",
        "--pick", "--yes",
    ], input="all\n")
    assert res.exit_code == 0, res.output
    assert len(outs) == 2
    # distinct output paths — no clobber
    assert outs[0] != outs[1]
    assert len({str(o) for o in outs}) == 2


def test_clip_video_defaults_to_reencode(tmp_path, monkeypatch):
    """Aligned with the web app: a video clip re-encodes (frame-exact) by default."""
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--yes"])
    assert res.exit_code == 0, res.output
    assert cap.get("cut_clip", {}).get("lossless") is False  # re-encode via ffmpeg
    assert "mkvmerge" not in cap


def test_clip_audio_defaults_to_lossless(tmp_path, monkeypatch):
    """Audio stays a lossless copy by default (the web app never re-encodes audio)."""
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "audio", "--yes"])
    assert res.exit_code == 0, res.output
    assert "mkvmerge" in cap  # lossless audio → mkvmerge copy, not a re-encode
    assert "cut_clip" not in cap


def test_clip_video_lossless_flag_forces_copy(tmp_path, monkeypatch):
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--lossless", "--yes"])
    assert res.exit_code == 0, res.output
    # explicit --lossless → an ffmpeg stream copy: mkvmerge would run on to the next
    # keyframe past the end (the server's auto backend makes the same choice)
    assert "mkvmerge" not in cap
    assert cap["cut_clip"]["lossless"] is True


def test_clip_video_reencode_uses_hardware_when_available(tmp_path, monkeypatch):
    """A video re-encode auto-detects the iGPU and uses h264_vaapi when present."""
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "vaapi_h264_available", lambda *a, **k: True)
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--yes"])
    assert res.exit_code == 0, res.output
    assert cap["cut_clip"]["video_encoder"] == "h264_vaapi"
    assert cap["cut_clip"]["vaapi_device"]


def test_clip_video_reencode_software_when_no_igpu(tmp_path, monkeypatch):
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "vaapi_h264_available", lambda *a, **k: False)
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--yes"])
    assert res.exit_code == 0, res.output
    assert cap["cut_clip"]["video_encoder"] == "libx264"
    assert cap["cut_clip"]["vaapi_device"] is None


def test_clip_no_hwaccel_forces_software(tmp_path, monkeypatch):
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "vaapi_h264_available", lambda *a, **k: True)  # iGPU present…
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--no-hwaccel", "--yes"])
    assert res.exit_code == 0, res.output
    assert cap["cut_clip"]["video_encoder"] == "libx264"  # …but forced to software


def test_search_langs_threaded_to_resolve(tmp_path, monkeypatch):
    """--langs reaches resolve_subtitles, which drives language-aware sidecar +
    embedded-track auto-selection (find_sidecar / best_track)."""
    v = tmp_path / "movie.mkv"; v.write_bytes(b"")
    cap = {}
    cue = Cue(index=0, start=1.0, end=2.0, text="hello there")

    def fake_resolve(*, subs, video, track, langs):
        cap["langs"] = langs
        return ResolvedSubtitles([cue], None)

    monkeypatch.setattr(cli, "resolve_subtitles", fake_resolve)
    res = runner.invoke(cli.app, ["search", "hello", "-v", str(v), "--langs", "es,en"])
    assert res.exit_code == 0, res.output
    assert cap["langs"] == "es,en"


# --- EPUB3 media-overlay audiobooks -----------------------------------------

def test_search_epub_audiobook(tmp_path):
    epub = _build_epub(tmp_path / "book.epub")
    res = runner.invoke(cli.app, ["search", "resistance is futile", "-v", str(epub)])
    assert res.exit_code == 0, res.output
    assert "EPUB audiobook" in res.output
    assert "Resistance is futile" in res.output


def test_clip_epub_cuts_matched_line_from_embedded_audio(tmp_path, monkeypatch):
    epub = _build_epub(tmp_path / "book.epub")
    cap = {}

    def fake_cut(source, rng, **kw):
        # Mimic the real cut_clip: when `out` is None it auto-names next to the
        # *source* (which for EPUB is the audio extracted into a TemporaryDirectory).
        cap.update(source=source, rng=rng, kw=kw)
        out = kw.get("out")
        if out is None:
            src = Path(source)
            out = src.with_name(f"{src.stem}_clip.mka")
        out = Path(out)
        out.write_bytes(b"clip")
        return out

    monkeypatch.setattr(cli, "cut_clip", fake_cut)
    res = runner.invoke(cli.app, ["clip", "become one with the borg", "-v", str(epub), "--yes"])
    assert res.exit_code == 0, res.output
    assert "EPUB audiobook" in res.output
    assert cap["kw"]["kind"] == "audio" and cap["kw"]["lossless"] is True
    # The cue is 0.0–3.5s; default before/after = 2.0s, clamped at 0.
    assert cap["rng"].start == 0.0
    assert cap["rng"].end == pytest.approx(5.5)
    # Cut from the extracted embedded audio member, not the .epub itself.
    assert cap["source"].name == "part1.mp4"
    # Regression: with no --out the clip must be auto-named next to the *epub*,
    # not next to the extracted audio (which lives in a temp dir deleted on exit).
    out_path = cap["kw"]["out"]
    assert out_path is not None, "cut_clip called with out=None → clip lands in the deleted temp dir"
    assert out_path.parent == epub.parent
    # And the file the CLI reported writing must still exist afterwards.
    assert out_path.exists(), "reported clip does not exist after the command returned"
    assert str(out_path) in res.output


def test_clip_epub_rejects_split_channels(tmp_path):
    epub = _build_epub(tmp_path / "book.epub")
    res = runner.invoke(cli.app, ["clip", "borg", "-v", str(epub), "--split-channels"])
    assert res.exit_code == 2
    assert "doesn't apply to an EPUB" in res.output


def test_clip_epub_no_lossless_re_encodes(tmp_path, monkeypatch):
    epub = _build_epub(tmp_path / "book.epub")
    cap = {}
    monkeypatch.setattr(cli, "cut_clip",
                        lambda source, rng, **kw: (cap.update(kw), kw.get("out"))[1])
    res = runner.invoke(cli.app, ["clip", "borg", "-v", str(epub), "--no-lossless", "--yes"])
    assert res.exit_code == 0, res.output
    assert cap["lossless"] is False


def test_clip_audio_only_source_coerces_video_to_audio(tmp_path, monkeypatch):
    """A `-t video` request against an audio-only source (podcast/audiobook) cuts
    an audio clip instead of asking ffmpeg to map a non-existent video stream."""
    v = tmp_path / "episode.mp3"; v.write_bytes(b"")
    cap = _stub_clip_backends(monkeypatch, tmp_path)
    res = runner.invoke(cli.app, ["clip", "x", "-v", str(v), "-t", "video", "--yes"])
    assert res.exit_code == 0, res.output
    assert "audio-only" in res.output
    # Audio default → lossless mkvmerge copy, never the video re-encode path.
    assert "mkvmerge" in cap and "cut_clip" not in cap


def test_clip_audio_format_passes_codec_to_cut_clip(tmp_path, monkeypatch):
    v = tmp_path / "movie.mkv"
    v.write_bytes(b"")
    cue = Cue(index=0, start=10.0, end=12.0, text="i'll be back")
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles([cue], None))
    monkeypatch.setattr(cli, "search", lambda *a, **k: [Match(100.0, (cue,), "i'll be back")])
    captured = {}

    def fake_cut(video, rng, **kwargs):
        captured.update(kwargs)
        out = kwargs.get("out") or tmp_path / "clip.wav"
        return out

    monkeypatch.setattr(cli, "cut_clip", fake_cut)
    res = runner.invoke(
        cli.app,
        ["clip", "be back", "-v", str(v), "-t", "audio", "--audio-format", "flac", "--yes"],
    )
    assert res.exit_code == 0, res.output
    assert captured.get("audio_codec") == "flac"
    assert "full-mix lossless flac" in res.output


# --- clip.nowplaying helpers (M15) ---------------------------------------------------


def _sess(i, device, path="/m/a.mkv", **kw):
    return {"id": i, "device": device, "user": "alex", "client": "Jellyfin Android TV",
            "title": "T", "path": path, "note": None if path else "Not in the library.", **kw}


def test_pick_session_takes_the_only_library_one():
    tv, song = _sess("a", "Living room TV"), _sess("b", "Pixel", path=None)
    assert cli.pick_session([tv, song], None) is tv


def test_pick_session_by_id_or_name_part():
    tv, phone = _sess("a", "Living room TV"), _sess("b", "Pixel")
    assert cli.pick_session([tv, phone], "b") is phone
    assert cli.pick_session([tv, phone], "living") is tv


def test_pick_session_ambiguous_lists_the_choices():
    with pytest.raises(cli.CliError) as exc:
        cli.pick_session([_sess("a", "TV"), _sess("b", "Pixel")], None)
    assert exc.value.code == "ambiguous" and "a = TV" in str(exc.value)


def test_pick_session_explains_nothing_to_clip():
    with pytest.raises(cli.CliError, match="Nothing is playing"):
        cli.pick_session([], None)
    with pytest.raises(cli.CliError, match="Not in the library"):
        cli.pick_session([_sess("b", "Pixel", path=None)], None)
    with pytest.raises(cli.CliError, match="Not in the library"):
        cli.pick_session([_sess("b", "Pixel", path=None)], "pixel")
    with pytest.raises(cli.CliError, match="matches 'bedroom'"):
        cli.pick_session([_sess("b", "Pixel")], "bedroom")


def test_cues_before_picks_the_line_at_or_before_the_playhead():
    cues = [{"start": 1, "end": 3, "text": "a"}, {"start": 4, "end": 6, "text": "b"},
            {"start": 9, "end": 11, "text": "c"}]
    assert [c["text"] for c in cli.cues_before(cues, 8)] == ["b"]
    assert [c["text"] for c in cli.cues_before(cues, 9)] == ["c"]
    assert [c["text"] for c in cli.cues_before(cues, 10, 2)] == ["b", "c"]
    assert cli.cues_before(cues, 0.5) == []


def test_format_clock():
    assert cli.format_clock(65) == "1:05"
    assert cli.format_clock(3725.9) == "1:02:05"


# --- review fixes (M18 review) ----------------------------------------------------------


def test_stdin_that_isnt_json_is_a_usage_error_not_a_recursion():
    from quipclipper.cli import _read_items
    from quipclipper.client import CliError

    with pytest.raises(CliError, match="isn't JSON") as exc:
        _read_items("not json at all")
    assert exc.value.exit_code == 2
    with pytest.raises(CliError):
        _read_items('{"path": "/a"}\n{"trunc')


def test_settings_set_is_refused_with_safe(tmp_path):
    from quipclipper.cli import main

    assert main(["--safe", "settings.set", "server", "http://x"]) == 5


def test_template_segments_fit_a_linux_file_name():
    from quipclipper.naming import MAX_SEGMENT_BYTES, render_clip_template

    out = render_clip_template("{cue}_{folder}", {"cue": "あ" * 80, "folder": "x" * 120})
    assert len(out.encode()) <= MAX_SEGMENT_BYTES
    out.encode().decode("utf-8")  # cut on a character boundary


def test_browse_listing_marks_the_dialogue_index(capsys):
    """library.browse rows carry index_state; the listing tags indexed and no-subs files."""
    cli._fmt_entries({"entries": [
        {"name": "Season 1", "path": "/m/Season 1", "is_dir": True, "index_state": None},
        {"name": "a.mkv", "path": "/m/a.mkv", "is_video": True, "index_state": "indexed"},
        {"name": "b.mkv", "path": "/m/b.mkv", "is_video": True, "index_state": "no_subs"},
        {"name": "c.mkv", "path": "/m/c.mkv", "is_video": True, "index_state": "not_indexed"},
    ]})
    lines = capsys.readouterr().out.splitlines()
    assert "[indexed]" in lines[1] and "[no subs]" in lines[2]
    assert "[" not in lines[0] and "[" not in lines[3]


def test_search_hits_name_the_subtitles_they_came_from(tmp_path, monkeypatch, capsys):
    v = tmp_path / "movie.mkv"
    v.write_bytes(b"")
    srt = tmp_path / "movie.en.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nMake it so.\n")

    def hit():
        out = runner.invoke(cli.app, ["--json", "search", "make it so", "-v", str(v)]).stdout
        got = json.loads(out)["matches"][0]
        return {k: got[k] for k in ("source", "track", "sidecar") if k in got}

    assert hit() == {"source": "sidecar", "sidecar": "movie.en.srt"}
    cue = Cue(index=0, start=1.0, end=2.0, text="Make it so.")
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles([cue], None, 3))
    assert hit() == {"source": "embedded", "track": 3}

    row = {"file": "movie.mkv", "text": "Make it so.", "score": 100}
    cli._fmt_matches({"matches": [
        {**row, "source": "embedded", "track": 3},
        {**row, "source": "sidecar", "sidecar": "movie.en.srt"},
        {**row, "source": "machine", "machine": True}, row]})
    heads = [x for x in capsys.readouterr().out.splitlines() if x.startswith("[")]
    assert [x.split("(score 100)")[1] for x in heads] == ["  s:3", "  movie.en.srt", "", ""]


def test_folder_search_says_what_it_left_out_even_with_no_matches(capsys):
    # SR-3/PA-1 (review 2): "No matches." returned before the notice, which is when it is
    # needed (nothing indexed yet), and changed files were never mentioned.
    cli._fmt_matches({"matches": [], "files_scanned": 0, "not_indexed": 40, "changed": 3,
                      "capped": True})
    out = capsys.readouterr()
    assert "No matches." in out.out
    assert "40 files not indexed yet" in out.err and "index.library" in out.err
    assert "3 files whose subtitles changed" in out.err and "index.reindex-changed" in out.err


def test_folder_search_says_what_the_line_index_has_not_reached(capsys):
    cli._fmt_matches({"matches": [], "files_scanned": 9, "still_indexing": 1200,
                      "capped": True})
    err = capsys.readouterr().err
    assert "1200 files the server is still preparing" in err and "index.lines" in err


def test_folder_search_says_when_it_shows_only_the_best(capsys):
    cli._fmt_matches({"matches": [{"index": 0, "text": "x", "score": 100}],
                      "count": 900, "truncated": True})
    assert "the best 1 of 900 matches" in capsys.readouterr().err


def test_fmt_job_lists_the_metadata_files_written(capsys):
    """item.fetch-metadata's job result prints one line per sidecar written (M6)."""
    from quipclipper.cli import _fmt_job
    _fmt_job({"id": "j1", "status": "done", "label": "metadata: V.mp4", "progress": "ok",
              "result": {"status": "ok", "id": "dQw4w9WgXcQ", "written": ["V.nfo", "V-thumb.jpg"]}})
    out = capsys.readouterr().out.splitlines()
    assert out == ["j1  done  metadata: V.mp4", "  progress: ok", "  wrote V.nfo", "  wrote V-thumb.jpg"]


def test_fmt_job_gives_a_transcriptions_percent_and_time_left(capsys):
    from quipclipper.cli import _fmt_job
    _fmt_job({"id": "j2", "status": "running", "label": "Transcribe the whole file of a.mkv",
              "progress": "13:30 of 54:00 transcribed", "progress_done": 810.0,
              "progress_total": 3240.0, "progress_left": 1500.0})
    out = capsys.readouterr().out.splitlines()
    assert out[1] == "  progress: 13:30 of 54:00 transcribed (25%, about 25 min left)"
