"""Still frames (M20): which frame is saved, its shape and format, the line drawn on it, and
the CLI on a local file."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from test_burn_subs import needs_libass
from typer.testing import CliRunner

from quipclipper import cli
from quipclipper import still as still_mod
from quipclipper.models import Cue
from quipclipper.still import _filters, _seek, free_path, has_picture, lines_at, save_still

runner = CliRunner()
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                                  reason="needs ffmpeg")


def _ffmpeg(*args) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True,
                          capture_output=True).stdout


def _gray(path: Path) -> bytes:
    return _ffmpeg("-i", path, "-f", "rawvideo", "-pix_fmt", "gray", "-")


def _size(path: Path) -> tuple[str, int, int]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                          "stream=codec_name,width,height", "-of", "json", str(path)],
                         check=True, capture_output=True, text=True).stdout
    (s,) = json.loads(out)["streams"]
    return s["codec_name"], s["width"], s["height"]


@pytest.fixture
def steps(tmp_path) -> Path:
    """One second at 10 frames a second, each frame a lighter gray than the one before."""
    src = tmp_path / "steps.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:size=320x180:rate=10:duration=1,"
            "geq=lum='16+10*N':cb=128:cr=128", "-c:v", "ffv1", src)
    return src


# --- which frame ------------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize("at,frame", [(0, 0), (0.05, 0), (0.3, 3), (0.35, 3), (0.39, 3),
                                      (0.4, 4), (0.95, 9), (1.0, 9), (1.7, 9)])
def test_it_is_the_frame_a_player_shows_at_that_time(steps, tmp_path, at, frame):
    got = save_still(steps, at, tmp_path / "x.png")
    level = _gray(got)[0]
    assert round((level / 255 * 219) / 10) == frame  # limited-range luma, 10 a frame


@pytest.mark.parametrize("at,rate,seek", [
    (2.0, "25/1", 1.962), (0.01, "25/1", 0.0), (2.0, "0/0", 2.0), (2.0, None, 2.0),
    (2.0, "1000/1", 2.0)])
def test_the_seek_goes_just_under_a_frame_back(at, rate, seek):
    assert _seek(at, rate) == pytest.approx(seek)


@needs_ffmpeg
def test_past_the_end_says_so_and_leaves_the_file_there_alone(steps, tmp_path):
    out = tmp_path / "x.png"
    out.write_bytes(b"mine")
    with pytest.raises(RuntimeError, match="no frame at 00:00:05.000"):
        save_still(steps, 5, out)
    assert out.read_bytes() == b"mine"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["steps.mkv", "x.png"]


# --- the picture ------------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize("fmt,codec", [("png", "png"), ("jpeg", "mjpeg")])
def test_format_and_square_pixels(tmp_path, fmt, codec):
    src = tmp_path / "dvd.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=72x48:rate=5:duration=1,setsar=32/27",
            "-c:v", "ffv1", src)
    # A % in a name is not a pattern.
    got = save_still(src, 0.5, tmp_path / "sub" / f"100%03d.{fmt}", fmt=fmt)
    assert got.name == f"100%03d.{fmt}" and _size(got) == (codec, 85, 48)


def test_untagged_hd_is_read_as_bt709_and_jpeg_written_as_bt601():
    assert "in_color_matrix=bt709" in _filters({"height": 1080}, "png", None)
    assert "in_color_matrix" not in _filters({"height": 480}, "png", None)
    assert "in_color_matrix" not in _filters({"height": 1080, "color_space": "bt2020nc"}, "png", None)
    jpeg = _filters({"height": 480}, "jpeg", "ass=X")
    assert jpeg.index("format=rgb24") < jpeg.index("ass=X") < jpeg.index("out_color_matrix=bt601")


@needs_ffmpeg
def test_cover_art_is_not_video(tmp_path):
    cover, song = tmp_path / "cover.png", tmp_path / "song.mp3"
    _ffmpeg("-f", "lavfi", "-i", "color=c=red:size=32x32", "-frames:v", "1", cover)
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=1", "-i", cover, "-map", "0", "-map", "1",
            "-c:v", "copy", "-disposition:v", "attached_pic", song)
    assert not has_picture(song)
    with pytest.raises(RuntimeError, match="song.mp3 has no video"):
        save_still(song, 0, tmp_path / "x.png")


# --- the line ---------------------------------------------------------------------------


def test_the_lines_on_screen_at_a_time():
    a, b = Cue(0, 1.0004, 2, "a"), Cue(1, 2, 3, "b")
    assert lines_at([a, b], 1.0) == [a]  # a start rounded to the millisecond
    assert lines_at([a, b], 2.0) == [b]
    assert lines_at([a, b, Cue(2, 3, 4, " ")], 3.5) == []


@needs_libass
def test_the_line_on_screen_is_drawn(steps, tmp_path, monkeypatch):
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(still_mod.tempfile, "tempdir", str(temp))
    cues = [Cue(0, 0.2, 0.6, "HELLO"), Cue(1, 0.6, 0.8, "LATER")]
    plain = save_still(steps, 0.3, tmp_path / "plain.png")
    burned = save_still(steps, 0.3, tmp_path / "burned.png", burn_cues=cues)
    assert max(_gray(plain)) < 100 and max(_gray(burned)) > 200
    half = len(_gray(burned)) // 2
    assert max(_gray(burned)[:half]) < 100  # at the bottom
    with pytest.raises(RuntimeError, match="No subtitle line is on screen at 00:00:00.900"):
        save_still(steps, 0.9, tmp_path / "none.png", burn_cues=cues)
    assert not (tmp_path / "none.png").exists() and list(temp.iterdir()) == []


# --- the CLI on a local file ------------------------------------------------------------


@pytest.fixture
def local(monkeypatch, tmp_path):
    for var in ("QC_URL", "QC_API_TOKEN", "QC_API_TOKEN_FILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    got = []

    def fake(video, at, out, **kw):
        got.append((at, out, kw))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"picture")
        return out

    monkeypatch.setattr(cli, "save_still", fake)
    monkeypatch.setattr(cli, "has_picture", lambda p: True)
    (tmp_path / "movie.mkv").write_bytes(b"")
    (tmp_path / "movie.srt").write_text("1\n00:01:02,000 --> 00:01:04,000\nMake it so.\n")
    (tmp_path / "talk.mp3").write_bytes(b"")
    return got


def _still(tmp_path, *args, media="movie.mkv"):
    return runner.invoke(cli.app, ["--local", "clip.still", str(tmp_path / media), *args])


def test_cli_names_it_like_a_clip_and_never_over_another(tmp_path, local):
    for _ in range(2):
        res = _still(tmp_path, "--at", "62.4")
        assert res.exit_code == 0, res.output
    assert [out.name for _at, out, _kw in local] == ["movie_00-01-02.png", "movie_00-01-02_2.png"]
    assert local[0][0] == 62.4 and local[0][2] == {"fmt": "png", "burn_cues": None, "burn_style": None, "crop": None, "resolution": None}


def test_cli_template_format_and_line(tmp_path, local):
    res = _still(tmp_path, "--at", "63", "--format", "jpeg", "--burn-subs", "--cue-text",
                 "Make it so", "--template", "{source}/{timestamp}_{cue}",
                 "--out-dir", str(tmp_path / "out"))
    assert res.exit_code == 0, res.output
    ((_at, out, kw),) = local
    assert out == tmp_path / "out" / "movie" / "00-01-03_Make_it_so.jpg"
    assert kw["fmt"] == "jpeg" and [c.text for c in kw["burn_cues"]] == ["Make it so."]


@pytest.mark.parametrize("args,media,why", [
    (("--at", "1"), "talk.mp3", "talk.mp3 has no video"),
    ((), "movie.mkv", "--at"),
    (("--at", "-1"), "movie.mkv", "--at"),
])
def test_cli_refuses_what_has_no_frame(tmp_path, local, args, media, why):
    res = _still(tmp_path, *args, media=media)
    assert res.exit_code == 2 and why in res.output
    assert local == []


def test_batches_skip_saved_frames():
    rows = [{"kind": "video", "path": "a"}, {"kind": "image", "path": "b"}, {"path": "c"}]
    assert [r["path"] for r in cli._cuttable(rows)] == ["a", "c"]


def test_free_path(tmp_path):
    (tmp_path / "x.png").write_bytes(b"")
    assert free_path(tmp_path / "y.png").name == "y.png"
    assert free_path(tmp_path / "x.png", lambda p: p.name == "x_2.png").name == "x_3.png"
