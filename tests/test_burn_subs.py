"""Subtitles burned into a video clip (M20): the ASS file, the ffmpeg command, a real cut
whose frames show them, and the CLI's option."""

import shutil
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from quipclipper import cli
from quipclipper import clip as clip_mod
from quipclipper.clip import ClipRange, _ass_filter, _ffmpeg_args, cut_clip, render_clip_ass
from quipclipper.models import Cue, Match
from quipclipper.subtitles import ResolvedSubtitles

runner = CliRunner()


def _has_ass_filter() -> bool:
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True)
    return " ass " in out.stdout


needs_libass = pytest.mark.skipif(not _has_ass_filter(), reason="needs an ffmpeg with libass")


def _events(ass: str) -> list[str]:
    return [x for x in ass.splitlines() if x.startswith("Dialogue:")]


# --- the ASS file -----------------------------------------------------------------------


def test_lines_are_shifted_to_the_clip_and_clamped_to_it():
    cues = [Cue(0, 1, 4, "Ends at the cut"), Cue(1, 3, 5.25, "Starts before"),
            Cue(2, 5, 7, "Inside"), Cue(3, 7.5, 20, "Runs past"), Cue(4, 8, 9, "After")]
    assert _events(render_clip_ass(cues, window_start=4, window_end=8)) == [
        "Dialogue: 0,0:00:00.00,0:00:01.25,Default,,0,0,0,,Starts before",
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Inside",
        "Dialogue: 0,0:00:03.50,0:00:04.00,Default,,0,0,0,,Runs past",
    ]


def test_no_line_in_the_window_gives_no_file():
    assert render_clip_ass([Cue(0, 1, 2, "x")], window_start=4, window_end=8) is None


def test_text_is_never_read_as_ass_codes_and_copies_of_a_line_are_one():
    cues = [Cue(0, 0, 1, r"{\b1}C:\Now"), Cue(1, 2, 3, "glow"), Cue(2, 2, 3, "glow")]
    first, second = _events(render_clip_ass(cues, window_start=0, window_end=9))
    assert first.endswith(",,\\{\\\u2060b1}C:\\\u2060Now")
    assert second.endswith(",,glow")


def test_the_text_is_sized_to_the_picture_and_to_the_width_of_a_tall_one():
    def size(frame):
        ass = render_clip_ass([Cue(0, 0, 1, "x")], window_start=0, window_end=1, frame=frame)
        assert f"PlayResX: {frame[0]}\nPlayResY: {frame[1]}" in ass
        return float(ass.split("Style: Default,sans-serif,")[1].split(",")[0])
    assert size((1920, 1080)) == 62.0 == size((1440, 1080))
    assert size((1080, 1920)) == pytest.approx(46.5)


@pytest.mark.parametrize("info,frame", [
    ({"width": 1280, "height": 720}, (1280, 720)),
    ({"width": 720, "height": 480, "sample_aspect_ratio": "32:27"}, (853, 480)),
    ({"width": 720, "height": 480, "sample_aspect_ratio": "0:1"}, (720, 480)),
    ({"width": 1280, "height": 720, "side_data_list": [{"rotation": -90}]}, (720, 1280)),
    (None, (1920, 1080)),
])
def test_the_frame_is_the_picture_as_shown(monkeypatch, info, frame):
    monkeypatch.setattr(clip_mod, "_probe_streams", lambda *a, **k: [info] if info else [])
    assert clip_mod._shown_frame("x.mkv") == frame


# --- the command ------------------------------------------------------------------------


@pytest.mark.parametrize("encoder,vf", [
    ("libx264", "ass=X"), ("h264_vaapi", "ass=X,format=nv12,hwupload")])
def test_the_filter_joins_the_re_encode(encoder, vf):
    args = _ffmpeg_args(source=Path("in.mkv"), rng=ClipRange(4, 8), kind="video",
                        out=Path("out.mp4"), lossless=False, fps=15, width=480,
                        video_encoder=encoder, burn_filter="ass=X")
    assert args[args.index("-vf") + 1] == vf and args.count("-vf") == 1


def test_a_cut_without_burning_has_no_filter():
    args = _ffmpeg_args(source=Path("in.mkv"), rng=ClipRange(4, 8), kind="video",
                        out=Path("out.mp4"), lossless=False, fps=15, width=480)
    assert "-vf" not in args


@pytest.mark.parametrize("kw", [{"kind": "video", "lossless": True},
                                {"kind": "audio", "lossless": False}])
def test_only_a_re_encoded_video_can_carry_them(tmp_path, kw):
    with pytest.raises(ValueError, match="burn_cues"):
        cut_clip(tmp_path / "x.mkv", ClipRange(0, 1), burn_cues=[Cue(0, 0, 1, "x")], **kw)


def test_an_ffmpeg_without_libass_is_named(tmp_path, monkeypatch):
    src = tmp_path / "x.mkv"
    src.write_bytes(b"")
    monkeypatch.setattr(clip_mod, "_probe_streams", lambda *a, **k: [])
    monkeypatch.setattr(clip_mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(clip_mod.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a, 8, "", "[AVFilterGraph @ 0x1] No such filter: 'ass'"))
    with pytest.raises(RuntimeError, match="built without libass"):
        cut_clip(src, ClipRange(0, 1), kind="video", lossless=False,
                 burn_cues=[Cue(0, 0, 1, "x")])


# --- a real cut -------------------------------------------------------------------------


def _brightest(path: Path, at: float) -> int:
    """The brightest pixel of the frame at ``at`` in the lower half of the picture."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(path),
                          "-frames:v", "1", "-vf", "crop=iw:ih/2:0:ih/2", "-f", "rawvideo",
                          "-pix_fmt", "gray", "-"], check=True, capture_output=True).stdout
    assert raw
    return max(raw)


@needs_libass
def test_a_burned_clip_shows_the_line_at_its_time_and_only_then(tmp_path, monkeypatch):
    src = tmp_path / "gray.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "color=c=gray:size=320x180:rate=25:duration=10", "-f", "lavfi",
                    "-i", "sine=frequency=440:duration=10", "-c:v", "libx264", "-g", "250",
                    "-c:a", "flac", str(src)], check=True)
    # A temp folder with every character the filtergraph gives a meaning.
    odd = tmp_path / "o'dd, [x];y:z"
    odd.mkdir()
    monkeypatch.setattr(clip_mod.tempfile, "tempdir", str(odd))
    cues = [Cue(0, 5, 7, "HELLO")]
    clips = {
        name: cut_clip(src, ClipRange(4, 8), kind="video", lossless=False,
                       out=tmp_path / f"{name}.mp4", burn_cues=burn)
        for name, burn in (("plain", None), ("burned", cues))
    }
    # The line is up at 5-7 s of the source: 1-3 s of the clip.
    for at, shown in ((0.5, False), (1.2, True), (2.8, True), (3.5, False)):
        assert _brightest(clips["plain"], at) < 160
        assert (_brightest(clips["burned"], at) > 200) is shown, at
    assert list(odd.iterdir()) == []  # the ASS file is gone


def test_the_filter_quotes_a_path_for_the_graph():
    assert _ass_filter("/tmp/a.ass", (853, 480)) == "ass=filename=/tmp/a.ass:original_size=853x480"


# --- the CLI ----------------------------------------------------------------------------


@pytest.fixture
def cut(monkeypatch, tmp_path):
    cues = [Cue(0, 10, 12, "x"), Cue(1, 13, 14, "y")]
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles(cues, None))
    monkeypatch.setattr(cli, "search", lambda *a, **k: [Match(100.0, (cues[0],), "x")])
    got = {"cues": cues}

    def fake(video, rng, **kw):
        got.update(kw)
        return tmp_path / "clip.mp4"

    monkeypatch.setattr(cli, "cut_clip", fake)
    (tmp_path / "movie.mkv").write_bytes(b"")
    (tmp_path / "talk.mp3").write_bytes(b"")
    return got


def _clip(tmp_path, *args, media="movie.mkv"):
    return runner.invoke(cli.app, ["clip", *args, "-v", str(tmp_path / media), "--yes"])


@pytest.mark.parametrize("args", [("x",), ("--start", "10", "--end", "12")])
def test_cli_burns_the_lines_search_reads(tmp_path, cut, args):
    res = _clip(tmp_path, *args, "--burn-subs")
    assert res.exit_code == 0, res.output
    assert cut["burn_cues"] == cut["cues"] and cut["lossless"] is False


def test_cli_burns_nothing_unasked(tmp_path, cut):
    assert _clip(tmp_path, "x").exit_code == 0
    assert cut["burn_cues"] is None


@pytest.mark.parametrize("args,why", [
    (("--lossless",), "can't be combined with --lossless"),
    (("-t", "audio"), "only applies to --type video"),
    (("-t", "gif"), "only applies to --type video"),
])
def test_cli_refuses_what_cannot_be_burned(tmp_path, cut, args, why):
    res = _clip(tmp_path, "x", "--burn-subs", *args)
    assert res.exit_code == 2 and why in res.output
    assert "burn_cues" not in cut


def test_cli_audio_file_is_cut_as_audio_all_the_same(tmp_path, cut):
    res = _clip(tmp_path, "x", "--burn-subs", "--backend", "ffmpeg", media="talk.mp3")
    assert res.exit_code == 0, res.output
    assert cut["kind"] == "audio" and cut["burn_cues"] is None


def test_cli_says_when_there_is_nothing_to_burn(tmp_path, cut, monkeypatch):
    monkeypatch.setattr(cli, "_resolve", lambda *a, **k: ResolvedSubtitles([], None))
    res = _clip(tmp_path, "--start", "1", "--end", "2", "--burn-subs")
    assert res.exit_code == 1 and "no subtitles to burn in" in res.output
    assert "burn_cues" not in cut
