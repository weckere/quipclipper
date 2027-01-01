"""Output resolution, quality and the size estimate (M20): the sizes, the ffmpeg command (the
one of old without them), real cuts and stills, the estimate's arithmetic, and the CLI."""

import json
import subprocess
from pathlib import Path

import pytest
from test_burn_subs import _clip, cut, needs_libass  # noqa: F401 (cut: a fixture)
from test_crop import _probe_video
from test_still import _ffmpeg, _gray, _size, _still, local, needs_ffmpeg, runner  # noqa: F401

from quipclipper import cli
from quipclipper import clip as clip_mod
from quipclipper import estimate as est_mod
from quipclipper.clip import ClipRange, _ffmpeg_args, cut_clip
from quipclipper.crop import parse_crop
from quipclipper.encode import QUALITIES, RESOLUTIONS, asks_encode, fit
from quipclipper.estimate import SizeEstimate, about_size, estimate_clip, video_rate
from quipclipper.models import Cue
from quipclipper.still import save_still

HD = 1920 * 1080


# --- the size of the picture ------------------------------------------------------------


@pytest.mark.parametrize("frame,resolution,to", [
    ((3840, 2160), "1080p", (1920, 1080)), ((3840, 2160), "720p", (1280, 720)),
    ((1920, 1080), "1080p", None), ((1920, 1080), "720p", (1280, 720)),
    ((1920, 800), "1080p", None), ((1920, 800), "720p", (1280, 534)),  # a wide film
    ((1440, 1080), "720p", (960, 720)),
    ((1080, 1920), "720p", (720, 1280)),  # a phone's
    ((608, 1080), "720p", None),  # 9:16 out of 1080p fits an upright 720p
    ((1080, 1080), "720p", (720, 720)), ((1080, 1080), "1080p", None),
    ((853, 480), "720p", None), ((3840, 2160), "original", None), ((3840, 2160), None, None),
])
def test_a_picture_is_made_to_fit_and_never_enlarged(frame, resolution, to):
    assert fit(frame, resolution) == to


def test_whatever_the_shape_the_sides_are_even_and_inside():
    for name, box in RESOLUTIONS.items():
        for frame in ((1921, 1081), (3333, 1001), (999, 3001), (1283, 723)):
            to = fit(frame, name)
            if to:
                assert not to[0] % 2 and not to[1] % 2
                assert max(to) <= max(box) and min(to) <= min(box)


def test_what_asks_for_a_re_encode():
    assert not asks_encode(None, None) and not asks_encode("original", None)
    assert asks_encode("720p", None) and asks_encode(None, "balanced")


# --- the command ------------------------------------------------------------------------


def _args(**kw):
    return _ffmpeg_args(**{"source": Path("in.mkv"), "rng": ClipRange(4, 8), "kind": "video",
                           "out": Path("out.mp4"), "lossless": False, "fps": 15, "width": 480,
                           **kw})


# What a re-encoded clip's command was before these options existed.
_BEFORE = {
    "libx264": ["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", "4.000000", "-i", "in.mkv",
                "-t", "4.000000", "-map", "0:v:0?", "-map", "0:a?", "-c:v", "libx264",
                "-c:a", "aac", "-movflags", "+faststart", "out.mp4"],
    "h264_vaapi": ["ffmpeg", "-nostdin", "-y", "-v", "error", "-vaapi_device", "/dev/x",
                   "-ss", "4.000000", "-i", "in.mkv", "-t", "4.000000", "-map", "0:v:0?",
                   "-map", "0:a?", "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi",
                   "-qp", "24", "-c:a", "aac", "-movflags", "+faststart", "out.mp4"],
}


@pytest.mark.parametrize("encoder", _BEFORE)
@pytest.mark.parametrize("options", [{}, {"resolution": "original"}, {"quality": "balanced"}])
def test_without_the_options_the_command_is_the_one_of_old(tmp_path, monkeypatch, encoder,
                                                           options):
    src = tmp_path / "x.mkv"
    src.write_bytes(b"")
    ran = []
    monkeypatch.setattr(clip_mod, "_probe_streams", lambda *a, **k: [])
    monkeypatch.setattr(clip_mod, "plan_scale", lambda *a: pytest.fail("nothing to scale"))
    monkeypatch.setattr(clip_mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(clip_mod.subprocess, "run", lambda args, **k: (
        ran.append(args), subprocess.CompletedProcess(args, 0, "", ""))[1])
    cut_clip(src, ClipRange(4, 8), kind="video", lossless=False, out=tmp_path / "out.mp4",
             video_encoder=encoder, vaapi_device="/dev/x" if "vaapi" in encoder else None,
             **options)
    (args,) = ran
    names = {str(src): "in.mkv", str(tmp_path / "out.mp4"): "out.mp4"}
    assert [names.get(a, a) for a in args] == _BEFORE[encoder]


@pytest.mark.parametrize("quality,crf,qp", [("compact", "28", "29"), ("sharp", "18", "19")])
def test_a_quality_moves_the_encoders_own_setting(quality, crf, qp):
    args = _args(quality=quality)
    assert args[args.index("-crf") + 1] == crf and "-vf" not in args
    args = _args(quality=quality, video_encoder="h264_vaapi")
    assert args[args.index("-qp") + 1] == qp and args.count("-qp") == 1 and "-crf" not in args


@pytest.mark.parametrize("encoder,end", [("libx264", ""), ("h264_vaapi", ",format=nv12,hwupload")])
def test_the_picture_is_cropped_then_scaled_then_drawn_on(encoder, end):
    args = _args(video_encoder=encoder, crop=["crop=X"], scale=["scale=S"], burn_filter="ass=Y")
    assert args[args.index("-vf") + 1] == "crop=X,scale=S,ass=Y" + end
    assert args.count("-vf") == 1


@pytest.mark.parametrize("kw", [{"kind": "video", "lossless": True}, {"kind": "gif"},
                                {"kind": "audio", "lossless": False}])
@pytest.mark.parametrize("options", [{"resolution": "720p"}, {"quality": "sharp"}])
def test_only_a_re_encoded_video_takes_them(tmp_path, kw, options):
    with pytest.raises(ValueError, match="need a re-encoded video clip"):
        cut_clip(tmp_path / "x.mkv", ClipRange(0, 1), **kw, **options)


def test_an_unknown_name_is_said(tmp_path):
    for options, why in (({"resolution": "4k"}, "resolution must be one of original, 1080p"),
                         ({"quality": "best"}, "quality must be one of compact, balanced")):
        with pytest.raises(ValueError, match=why):
            cut_clip(tmp_path / "x.mkv", ClipRange(0, 1), kind="video", lossless=False, **options)


# --- real pictures ----------------------------------------------------------------------


@pytest.fixture
def small_boxes(monkeypatch):
    """The same arithmetic on pictures small enough to encode in no time."""
    monkeypatch.setitem(RESOLUTIONS, "1080p", (320, 180))
    monkeypatch.setitem(RESOLUTIONS, "720p", (160, 90))


@pytest.fixture
def pattern(tmp_path) -> Path:
    src = tmp_path / "pattern.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=4", "-f", "lavfi",
            "-i", "sine=duration=4", "-c:v", "libx264", "-g", "10", "-c:a", "flac", src)
    return src


@needs_ffmpeg
def test_a_clip_comes_out_at_the_resolution(pattern, tmp_path, small_boxes):
    def made(**kw):
        return _probe_video(cut_clip(pattern, ClipRange(0, 1), kind="video", lossless=False,
                                     out=tmp_path / "x.mp4", **kw))
    assert made(resolution="720p") == ("h264", 160, 90)
    assert made(resolution="1080p") == ("h264", 320, 180)
    assert made(resolution="720p", crop=parse_crop("1:1")) == ("h264", 90, 90)
    assert made(resolution="720p", crop=parse_crop("0,0,40,40")) == ("h264", 128, 72)


@needs_ffmpeg
def test_narrow_pixels_come_out_square(tmp_path, small_boxes):
    src = tmp_path / "wide.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=240x180:rate=5:duration=1,setsar=4/3",
            "-c:v", "ffv1", src)
    out = cut_clip(src, ClipRange(0, 1), kind="video", lossless=False, out=tmp_path / "x.mp4",
                   resolution="720p")
    (s,) = clip_mod._probe_streams(out, "v:0", fields="width,height,sample_aspect_ratio")
    assert (s["width"], s["height"], s.get("sample_aspect_ratio", "1:1")) == (160, 90, "1:1")


@needs_ffmpeg
def test_a_finer_quality_makes_a_larger_file(pattern, tmp_path):
    sizes = [cut_clip(pattern, ClipRange(0, 4), kind="video", lossless=False, quality=q,
                      out=tmp_path / f"{q}.mp4").stat().st_size for q in QUALITIES]
    assert sizes == sorted(sizes) and sizes[0] < sizes[-1]


@needs_libass
def test_lines_are_sized_for_the_final_picture(tmp_path, monkeypatch, small_boxes):
    src = tmp_path / "gray.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=640x360:rate=5:duration=1", "-c:v", "ffv1",
            src)
    frames = []
    real = clip_mod.render_clip_ass
    monkeypatch.setattr(clip_mod, "render_clip_ass",
                        lambda *a, **k: (frames.append(k["frame"]), real(*a, **k))[1])
    out = cut_clip(src, ClipRange(0, 1), kind="video", lossless=False, out=tmp_path / "x.mp4",
                   burn_cues=[Cue(0, 0, 1, "HELLO")], resolution="1080p")
    assert frames == [(320, 180)] and max(_gray(out)[:320 * 180]) > 200


@needs_ffmpeg
@pytest.mark.parametrize("fmt", ["png", "jpeg"])
def test_a_still_comes_out_at_the_resolution(pattern, tmp_path, small_boxes, fmt):
    def made(**kw):
        return _size(save_still(pattern, 1, tmp_path / f"x.{fmt}", fmt=fmt, **kw))[1:]
    assert made(resolution="720p") == (160, 90)
    assert made(resolution="1080p") == made() == (320, 180)
    assert made(resolution="720p", crop=parse_crop("1:1")) == (90, 90)


# --- the estimate -----------------------------------------------------------------------


@pytest.mark.parametrize("size,text", [
    (0, "about 1.0 KB"), (350_000, "about 340 KB"), (1023 * 1024, "about 1.0 MB"),
    (3_565_158, "about 3.4 MB"), (12.4 * 2**20, "about 12 MB"), (347 * 2**20, "about 350 MB"),
    (1.26 * 2**30, "about 1.3 GB")])
def test_a_size_is_said_in_two_digits(size, text):
    assert about_size(size) == text


def test_the_rate_follows_the_source_the_pixels_and_the_quality():
    def rate(source_rate=10e6, codec="h264", source=HD, kept=HD, made=HD, **kw):
        return video_rate(source_rate, codec, source, kept, made, **kw)
    assert rate() == pytest.approx(5.4e6) == rate(None)
    assert rate(20e6) == pytest.approx(5.4e6 * 2 ** 0.6)
    assert rate(10e6 / 1.3, "hevc") == pytest.approx(rate())
    assert rate(quality="balanced") == rate()
    assert rate(quality="sharp") == pytest.approx(2 * rate()) == 4 * rate(quality="compact")
    assert rate(made=HD / 4) == pytest.approx(rate() / 4 ** 0.8)
    assert rate(kept=HD / 4, made=HD / 4) == pytest.approx(rate() / 4)
    # The same picture at four times the pixels, scaled down, is the same clip.
    assert rate(10e6 * 4 ** 0.8, source=4 * HD, kept=4 * HD) == pytest.approx(rate())
    assert rate(encoder="h264_vaapi") == pytest.approx(1.5 * rate())


@needs_ffmpeg
def test_the_source_rate_is_that_of_the_clips_seconds(tmp_path):
    src = tmp_path / "two.mkv"  # two still seconds, then two of noise
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=160x90:rate=10:duration=2", "-f", "lavfi",
            "-i", "testsrc2=size=160x90:rate=10:duration=2", "-filter_complex",
            "[0][1]concat=n=2", "-c:v", "libx264", "-g", "10", src)
    quiet, busy = (est_mod._source_rate(src, ClipRange(a, a + 1), "10/1") for a in (0, 2.5))
    assert 0 < quiet * 3 < busy
    assert est_mod._source_rate(src, ClipRange(0, 1), "0/0") is None
    assert est_mod._source_rate(tmp_path / "gone.mkv", ClipRange(0, 1), "10/1") is None


@needs_ffmpeg
def test_an_estimate_counts_the_audio_kept_and_says_the_picture(tmp_path, monkeypatch,
                                                                 small_boxes):
    src = tmp_path / "x.mkv"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=10:duration=2", "-f", "lavfi",
            "-i", "sine=duration=2", "-map", "0", "-map", "1", "-map", "1", "-c:v", "libx264",
            "-c:a", "flac", "-ac:a:1", "2", src)
    monkeypatch.setattr(est_mod, "video_rate", lambda *a, **k: 1_000_000)
    both = estimate_clip(src, ClipRange(0, 2), resolution="720p")
    assert both == SizeEstimate((1_000_000 + 69_000 + 128_000) * 2 // 8, 2, 160, 90)
    assert estimate_clip(src, ClipRange(0, 2), audio_indices=[1]).bytes == 1_128_000 * 2 // 8
    cropped = estimate_clip(src, ClipRange(0, 2), crop=parse_crop("1:1"))
    assert (cropped.width, cropped.height) == (180, 180)
    song = tmp_path / "song.mka"
    _ffmpeg("-f", "lavfi", "-i", "sine=duration=1", song)
    with pytest.raises(RuntimeError, match="song.mka has no video"):
        estimate_clip(song, ClipRange(0, 1))


# --- the CLI ----------------------------------------------------------------------------


def test_cli_hands_them_over_and_says_the_size(tmp_path, cut, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(cli, "estimate_clip", lambda *a, **k: (
        asked.append(k), SizeEstimate(3_565_158, 6, 1280, 720))[1])
    res = _clip(tmp_path, "x", "--resolution", "720p", "--quality", "compact", "--no-hwaccel")
    assert res.exit_code == 0, res.output
    assert (cut["resolution"], cut["quality"]) == ("720p", "compact")
    assert "720p, compact quality" in res.output and "about 3.4 MB, 1280x720" in res.output
    (kw,) = asked
    assert (kw["resolution"], kw["quality"], kw["video_encoder"]) == ("720p", "compact", "libx264")


def test_cli_changes_nothing_unasked(tmp_path, cut):  # noqa: F811
    res = _clip(tmp_path, "x")  # an empty file: no size to say, and no reason to stop
    assert res.exit_code == 0 and "size:" not in res.output
    assert cut["resolution"] is None and cut["quality"] is None


@pytest.mark.parametrize("args,why", [
    (("--lossless",), "can't be combined with --lossless"),
    (("-t", "audio"), "only apply to --type video"),
    (("-t", "gif"), "a GIF is always 480 pixels wide")])
@pytest.mark.parametrize("option", [("--resolution", "720p"), ("--quality", "sharp")])
def test_cli_refuses_what_is_not_re_encoded(tmp_path, cut, args, why, option):  # noqa: F811
    res = _clip(tmp_path, "x", *option, *args)
    assert res.exit_code == 2 and why in " ".join(res.output.split())
    assert "quality" not in cut


def test_cli_original_goes_with_lossless(tmp_path, cut):  # noqa: F811
    assert _clip(tmp_path, "x", "--resolution", "original", "--lossless").exit_code == 0
    assert cut["lossless"] is True


def test_cli_cuts_an_audio_file_as_audio_all_the_same(tmp_path, cut):  # noqa: F811
    res = _clip(tmp_path, "x", "--quality", "sharp", "--backend", "ffmpeg", media="talk.mp3")
    assert res.exit_code == 0, res.output
    assert cut["kind"] == "audio" and cut["quality"] is None


def test_cli_still_takes_the_resolution(tmp_path, local):  # noqa: F811
    res = _still(tmp_path, "--at", "1", "--resolution", "720p")
    assert res.exit_code == 0, res.output
    assert local[0][2]["resolution"] == "720p"


@needs_ffmpeg
def test_cli_estimates_a_local_file(pattern, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(cli, "vaapi_h264_available", lambda *a: False)

    def run(*args):
        return runner.invoke(cli.app, ["--local", "--json", "clip.estimate", str(pattern), *args])
    res = run("--start", "1", "--end", "2", "--before", "0.5", "--after", "0",
              "--quality", "compact")
    assert res.exit_code == 0, res.output
    got = json.loads(res.output)
    want = estimate_clip(pattern, ClipRange(0.5, 2), quality="compact")
    assert got == want.as_dict() and got["seconds"] == 1.5 and got["text"].startswith("about ")
    assert json.loads(run().output)["seconds"] == pytest.approx(6, abs=0.1)  # all of it, padded
    for args, why in ((("--start", "3", "--end", "2"), "must come after"),
                      (("--crop", "big"), "must be a ratio"),
                      (("--before", "-1"), "can't be negative")):
        res = run(*args)
        assert res.exit_code == 2 and why in res.output
