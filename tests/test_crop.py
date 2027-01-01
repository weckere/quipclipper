"""The crop (M20): where the box sits, the filters, real cuts (video, GIF, still) whose
picture is that part of the source, and the CLI's options."""

import subprocess
from pathlib import Path

import pytest
from test_burn_subs import _brightest, _clip, cut, needs_libass  # noqa: F401 (cut: a fixture)
from test_still import _ffmpeg, _gray, _size, _still, local, needs_ffmpeg  # noqa: F401 (local too)

from quipclipper import cli
from quipclipper import clip as clip_mod
from quipclipper.clip import ClipRange, _ffmpeg_args, cut_clip
from quipclipper.crop import CROP_RATIOS, crop_filters, parse_crop
from quipclipper.models import Cue
from quipclipper.still import save_still

HD = (1920, 1080)


# --- where the box sits -----------------------------------------------------------------


@pytest.mark.parametrize("spec,at,frame,box", [
    ("9:16", None, HD, (656, 0, 608, 1080)),
    ("9:16", "0,50", HD, (0, 0, 608, 1080)),
    ("9:16", "100,0", HD, (1312, 0, 608, 1080)),
    ("1:1", "25,50", HD, (210, 0, 1080, 1080)),
    ("4:5", None, HD, (528, 0, 864, 1080)),
    ("16:9", None, HD, (0, 0, 1920, 1080)),
    ("16:9", "50,100", (1440, 1080), (0, 270, 1440, 810)),
    ("9:16", None, (1080, 1920), (0, 0, 1080, 1920)),
    ("21:9", None, HD, (0, 128, 1920, 822)),
    ("25,0,50,100", None, HD, (480, 0, 960, 1080)),
    ("0,0,100,100", None, (853, 481), (0, 0, 852, 480)),
    (" 10.5, 20 ,33.3,40 ", " ", HD, (202, 216, 640, 432)),
])
def test_the_box(spec, at, frame, box):
    assert parse_crop(spec, at).box(frame) == box


def test_the_box_is_even_and_inside_whatever_the_picture():
    for spec in (*CROP_RATIOS, "33.3,33.3,66.7,66.7", "0.1,0.1,50,50"):
        for at in ((None,) if "," in spec else ("0,0", "33,67", "100,100")):
            for frame in ((853, 480), (641, 359), (320, 181), (101, 333)):
                x, y, w, h = parse_crop(spec, at).box(frame)
                assert not any(v % 2 for v in (x, y, w, h)), (spec, at, frame)
                assert x >= 0 and y >= 0 and x + w <= frame[0] and y + h <= frame[1]


def test_no_crop_is_none():
    assert parse_crop(None) is None and parse_crop(" ", "") is None


@pytest.mark.parametrize("spec,at,why", [
    ("wide", None, "must be a ratio"), ("0:5", None, "must be a ratio"),
    ("1,2,3", None, "must be a ratio"), ("0,0,0,50", None, "must be a ratio"),
    ("nan,0,50,50", None, "must be a ratio"), ("-1,0,50,50", None, "must be a ratio"),
    ("60,0,50,50", None, "outside the picture"), ("1:1", "50", "position must be X,Y"),
    ("1:1", "0,101", "position must be X,Y"), ("0,0,50,50", "1,1", "goes with a ratio"),
    (None, "1,1", "needs a crop ratio")])
def test_what_is_not_a_crop_is_said(spec, at, why):
    with pytest.raises(ValueError, match=why):
        parse_crop(spec, at)


def test_a_crop_too_small_to_encode_is_refused():
    with pytest.raises(ValueError, match="2x18 pixels"):
        parse_crop("0,0,1,10").box((180, 180))


# --- the filters ------------------------------------------------------------------------


def test_pixels_are_made_square_first():
    assert crop_filters(parse_crop("1:1"), (640, 480), True) == (["crop=480:480:80:0"], (480, 480))
    assert crop_filters(parse_crop("1:1"), (853, 480), False) == (
        ["scale=853:480:flags=lanczos", "setsar=1", "crop=480:480:186:0"], (480, 480))


@pytest.mark.parametrize("kw,vf", [
    ({}, "crop=X,ass=Y"),
    ({"video_encoder": "h264_vaapi"}, "crop=X,ass=Y,format=nv12,hwupload"),
    ({"kind": "gif", "burn_filter": None}, "crop=X,fps=15,scale=480:-1:flags=lanczos")])
def test_the_crop_comes_first(kw, vf):
    args = _ffmpeg_args(**{"source": Path("in.mkv"), "rng": ClipRange(4, 8), "kind": "video",
                           "out": Path("out.mp4"), "lossless": False, "fps": 15, "width": 480,
                           "burn_filter": "ass=Y", "crop": ["crop=X"], **kw})
    assert args[args.index("-vf") + 1] == vf and args.count("-vf") == 1


@pytest.mark.parametrize("lossless", [True, False])
def test_a_cut_without_a_crop_is_as_before(tmp_path, monkeypatch, lossless):
    src = tmp_path / "x.mkv"
    src.write_bytes(b"")
    ran = []
    monkeypatch.setattr(clip_mod, "_probe_streams", lambda *a, **k: [])
    monkeypatch.setattr(clip_mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(clip_mod, "plan_crop", lambda *a: pytest.fail("nothing to crop"))
    monkeypatch.setattr(clip_mod.subprocess, "run", lambda args, **k: (
        ran.append(args), subprocess.CompletedProcess(args, 0, "", ""))[1])
    cut_clip(src, ClipRange(0, 1), kind="video", lossless=lossless, out=tmp_path / "o.mkv")
    (args,) = ran
    assert "-vf" not in args and ("copy" in args) is lossless


@pytest.mark.parametrize("kw", [{"kind": "video", "lossless": True},
                                {"kind": "audio", "lossless": False}])
def test_only_a_re_encoded_picture_can_be_cropped(tmp_path, kw):
    with pytest.raises(ValueError, match="crop needs"):
        cut_clip(tmp_path / "x.mkv", ClipRange(0, 1), crop=parse_crop("1:1"), **kw)


# --- real pictures ----------------------------------------------------------------------


@pytest.fixture
def ramp(tmp_path) -> Path:
    """320x180, two seconds: each column lighter than the one to its left."""
    src = tmp_path / "ramp.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=black:size=320x180:rate=10:duration=2,"
            "geq=lum='16+X/2':cb=128:cr=128", "-f", "lavfi", "-i", "sine=duration=2",
            "-c:v", "ffv1", "-c:a", "flac", src)
    return src


def _edges(path: Path, width: int) -> tuple[float, float]:
    """The source columns at the left and right edge of the first frame's top row."""
    row = _gray(path)[:width]
    return tuple((v / 255 * 219) * 2 for v in (row[2], row[width - 3]))


@needs_ffmpeg
@pytest.mark.parametrize("at,left", [("0,50", 0), ("50,50", 110), ("100,50", 218)])
def test_a_clip_is_that_part_of_the_picture(ramp, tmp_path, at, left):
    out = cut_clip(ramp, ClipRange(0.5, 1), kind="video", lossless=False,
                   out=tmp_path / "x.mp4", crop=parse_crop("9:16", at))
    assert _probe_video(out) == ("h264", 102, 180)
    assert _edges(out, 102) == (pytest.approx(left + 2, abs=8), pytest.approx(left + 99, abs=8))


def _probe_video(path: Path) -> tuple[str, int, int]:
    (s,) = clip_mod._probe_streams(path, "v:0", fields="codec_name,width,height")
    return s["codec_name"], s["width"], s["height"]


@needs_ffmpeg
def test_a_gif_is_cropped_before_it_is_scaled(ramp, tmp_path):
    out = cut_clip(ramp, ClipRange(0, 0.5), kind="gif", out=tmp_path / "x.gif", width=90,
                   crop=parse_crop("50,0,25,50"))
    assert _probe_video(out) == ("gif", 90, 101)  # 80x90 of it, 90 wide
    # Columns 160 to 240, as an average: a GIF's few grays are dithered.
    first = _gray(out)[:90 * 101]
    assert sum(first) / len(first) / 255 * 219 * 2 == pytest.approx(200, abs=20)


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["png", "jpeg"])
def test_a_still_is_cropped_like_the_clip(ramp, tmp_path, fmt):
    out = save_still(ramp, 1, tmp_path / f"x.{fmt}", fmt=fmt, crop=parse_crop("9:16", "100,50"))
    assert _size(out)[1:] == (102, 180)
    assert _edges(out, 102)[0] == pytest.approx(220, abs=8)


@needs_ffmpeg
def test_a_dvds_narrow_pixels_give_the_shape_asked_for(tmp_path):
    src = tmp_path / "dvd.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=72x48:rate=5:duration=1,setsar=32/27",
            "-c:v", "ffv1", src)
    out = cut_clip(src, ClipRange(0, 1), kind="video", lossless=False, out=tmp_path / "x.mp4",
                   crop=parse_crop("1:1"))
    (s,) = clip_mod._probe_streams(out, "v:0", fields="width,height,sample_aspect_ratio")
    assert (s["width"], s["height"]) == (48, 48)
    assert s.get("sample_aspect_ratio", "1:1") == "1:1"
    assert _size(save_still(src, 0, tmp_path / "x.png", crop=parse_crop("1:1")))[1:] == (48, 48)


@needs_libass
def test_burned_lines_are_laid_out_inside_the_crop(tmp_path):
    src = tmp_path / "gray.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=640x360:rate=10:duration=2", "-c:v", "ffv1",
            src)
    # Long enough to run past both sides of the crop if it were laid out in the whole frame.
    cues = [Cue(0, 0, 2, "ONE TWO THREE FOUR FIVE SIX SEVEN EIGHT NINE TEN")]
    crop = parse_crop("9:16")
    clip = cut_clip(src, ClipRange(0, 2), kind="video", lossless=False, out=tmp_path / "x.mp4",
                    burn_cues=cues, crop=crop)
    assert _probe_video(clip) == ("h264", 202, 360)
    still = save_still(src, 1, tmp_path / "x.png", burn_cues=cues, crop=crop)
    for picture in (_gray(clip)[:202 * 360], _gray(still)):
        bright = [i % 202 for i, v in enumerate(picture) if v > 200]
        assert bright and min(bright) >= 6 and max(bright) < 196  # clear of both edges
    assert _brightest(clip, 1) > 200


@needs_ffmpeg
def test_a_source_with_no_video_is_refused(tmp_path):
    song = tmp_path / "song.mka"
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=1", song)
    with pytest.raises(RuntimeError, match="song.mka has no video, so there is nothing to crop"):
        cut_clip(song, ClipRange(0, 1), kind="video", lossless=False, out=tmp_path / "x.mp4",
                 crop=parse_crop("1:1"))


# --- the CLI ----------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["video", "gif"])
def test_cli_hands_the_crop_over(tmp_path, cut, monkeypatch, kind):  # noqa: F811
    monkeypatch.setattr(cli, "has_picture", lambda p: True)
    res = _clip(tmp_path, "x", "-t", kind, "--crop", "9:16", "--crop-at", "20,50")
    assert res.exit_code == 0, res.output
    assert cut["crop"] == parse_crop("9:16", "20,50") and "cropped to 9:16" in res.output


def test_cli_crops_nothing_unasked(tmp_path, cut):  # noqa: F811
    assert _clip(tmp_path, "x").exit_code == 0
    assert cut["crop"] is None


@pytest.mark.parametrize("args,media,why", [
    (("--crop", "1:1", "--lossless"), "movie.mkv", "can't be combined with --lossless"),
    (("--crop", "1:1", "-t", "audio"), "movie.mkv", "only applies to --type video or gif"),
    (("--crop", "big"), "movie.mkv", "must be a ratio"),
    (("--crop-at", "1,1"), "movie.mkv", "needs a crop ratio"),
    (("--crop", "1:1"), "talk.mp3", "talk.mp3 has no video"),
    (("--crop", "1:1"), "movie.mkv", "movie.mkv has no video"),  # an empty file
])
def test_cli_refuses_what_cannot_be_cropped(tmp_path, cut, args, media, why):  # noqa: F811
    res = _clip(tmp_path, "x", *args, media=media)
    assert res.exit_code == 2 and why in res.output
    assert "crop" not in cut


def test_cli_still_takes_the_same_crop(tmp_path, local):  # noqa: F811
    res = _still(tmp_path, "--at", "1", "--crop", "25,0,50,100")
    assert res.exit_code == 0, res.output
    assert local[0][2]["crop"] == parse_crop("25,0,50,100")
    res = _still(tmp_path, "--at", "1", "--crop", "no")
    assert res.exit_code == 2 and "must be a ratio" in res.output and len(local) == 1
