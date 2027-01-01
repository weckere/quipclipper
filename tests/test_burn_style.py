"""Burned-in lines edited, sized and placed for one export (M20): the style, the file of
lines, real pictures, and the CLI's options. Without any of them nothing changes."""

import json
from pathlib import Path

import pytest
from test_burn_subs import _clip, cut, needs_libass  # noqa: F401 (cut: a fixture)
from test_crop import _ffmpeg
from test_still import _gray
from typer.testing import CliRunner

from quipclipper import cli
from quipclipper import clip as clip_mod
from quipclipper.burn import BURN_SIZES, BurnStyle, burn_style, load_burn_lines
from quipclipper.clip import ClipRange, cut_clip, render_clip_ass
from quipclipper.models import Cue
from quipclipper.still import save_still

ONE = [Cue(0, 0, 1, "x")]

# What `--burn-subs` alone has written since it came, to the letter.
AS_BEFORE = """\
[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, \
BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, \
BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,sans-serif,41.3,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,\
0,0,0,0,100,100,0,0,1,2.0,0.67,2,64,64,36,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,x
"""


def _style(**look) -> list[str]:
    ass = render_clip_ass(ONE, window_start=0, window_end=1, look=BurnStyle(**look))
    return ass.split("Style: Default,sans-serif,")[1].splitlines()[0].split(",")


def test_the_usual_look_is_unchanged():
    assert render_clip_ass(ONE, window_start=0, window_end=1, frame=(1280, 720)) == AS_BEFORE
    assert burn_style() is None and burn_style("normal", "bottom") == BurnStyle()


def _commands(monkeypatch, tmp_path, **kw) -> tuple[list[str], str]:
    """The ffmpeg command of a burned clip, and the ASS file it draws."""
    src = tmp_path / "x.mkv"
    src.write_bytes(b"")
    ran = []

    class Temp:
        name = "/tmp/lines.ass"

        def __init__(self, *_a, **_k):
            self.text = []

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            ran.append("".join(self.text))

        def write(self, text):
            self.text.append(text)

    def run(args, **_k):
        ran.append(args)
        return clip_mod.subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(clip_mod, "_probe_streams", lambda *a, **k: [])
    monkeypatch.setattr(clip_mod.shutil, "which", lambda name: name)
    monkeypatch.setattr(clip_mod.tempfile, "NamedTemporaryFile", Temp)
    monkeypatch.setattr(clip_mod.subprocess, "run", run)
    cut_clip(src, ClipRange(0, 1), kind="video", lossless=False, out=tmp_path / "y.mp4",
             burn_cues=ONE, **kw)
    ass, args = ran
    return args, ass


def test_a_clip_with_none_of_the_options_is_made_as_before(monkeypatch, tmp_path):
    args, ass = _commands(monkeypatch, tmp_path)
    assert args == [
        "ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", "0.000000",
        "-i", str(tmp_path / "x.mkv"), "-t", "1.000000", "-map", "0:v:0?", "-map", "0:a?",
        "-vf", "ass=filename=/tmp/lines.ass:original_size=1920x1080", "-c:v", "libx264",
        "-c:a", "aac", "-movflags", "+faststart", str(tmp_path / "y.mp4")]
    assert ass == render_clip_ass(ONE, window_start=0, window_end=1)
    # The options change what is drawn, never the command.
    again, styled = _commands(monkeypatch, tmp_path, burn_style=BurnStyle("large", "top"))
    assert again == args and styled != ass


def test_size_and_position():
    usual = _style()
    sizes = {size: float(_style(size=size)[0]) for size in BURN_SIZES}
    assert sizes["small"] < sizes["normal"] == 62.0 < sizes["large"]
    assert float(_style(size="large")[14]) > float(usual[14])  # the outline grows with it
    top = _style(position="top")
    assert [i for i, (a, b) in enumerate(zip(usual, top)) if a != b] == [16]
    assert (usual[16], top[16]) == ("2", "8")  # bottom centre, top centre
    for bad in ({"size": "huge"}, {"position": "left"}):
        with pytest.raises(ValueError, match="must be one of"):
            BurnStyle(**bad)


# --- the file of lines ------------------------------------------------------------------


@pytest.mark.parametrize("name,text", [
    ("x.json", json.dumps([{"start": 1, "end": 2.5, "text": "One:\ntwo", "speaker": None},
                           {"start": 3, "end": 4, "text": ""}, ])),
    ("x.srt", "1\n00:00:01,000 --> 00:00:02,500\nOne:\ntwo\n\n"
              "2\n00:00:03,000 --> 00:00:04,000\n\n"),
    ("x.vtt", "WEBVTT\n\n00:01.000 --> 00:02.500\n<i>One:</i>\ntwo\n"),
])
def test_lines_come_from_a_subtitle_file_or_json_with_their_breaks(tmp_path, name, text):
    (tmp_path / name).write_text(text)
    first = load_burn_lines(tmp_path / name)[0]
    assert (first.start, first.end, first.text) == (1, 2.5, "One:\ntwo")
    ass = render_clip_ass(load_burn_lines(tmp_path / name), window_start=0, window_end=9)
    assert ass.count("Dialogue:") == 1 and ass.endswith("One:\\Ntwo\n")  # a blank line isn't drawn


@pytest.mark.parametrize("name,text,why", [
    ("x.json", "{}", "no lines"), ("x.json", "[]", "no lines"), ("x.json", "nope", "JSON list"),
    ("x.json", '[{"start": 1, "text": "x"}]', "JSON list"),
    ("x.json", '[{"start": 1, "end": NaN, "text": "x"}]', "JSON list"),
    ("x.json", '[{"start": 1, "end": 2, "text": 3}]', "JSON list"),
    ("x.srt", "", "Could not parse"), (None, "", "No file of lines")])
def test_a_file_that_holds_none_says_so(tmp_path, name, text, why):
    if name:
        (tmp_path / name).write_text(text)
    with pytest.raises(ValueError, match=why):
        load_burn_lines(tmp_path / (name or "missing.srt"))


# --- real pictures ----------------------------------------------------------------------


@needs_libass
def test_a_clip_and_a_frame_show_them_larger_and_at_the_top(tmp_path):
    src = tmp_path / "gray.mkv"
    _ffmpeg("-f", "lavfi", "-i", "color=c=gray:size=320x180:rate=10:duration=2", "-c:v", "ffv1",
            src)
    cues = [Cue(0, 0, 2, "HELLO")]

    def rows(picture) -> list[int]:
        return sorted({i // 320 for i, v in enumerate(picture[:320 * 180]) if v > 200})

    heights = {}
    for size, position in (("normal", "bottom"), ("large", "top")):
        look = BurnStyle(size, position)
        clip = cut_clip(src, ClipRange(0, 2), kind="video", lossless=False,
                        out=tmp_path / f"{size}.mp4", burn_cues=cues, burn_style=look)
        still = save_still(src, 1, tmp_path / f"{size}.png", burn_cues=cues, burn_style=look)
        for what, path in (("clip", clip), ("still", still)):
            lit = rows(_gray(path))
            assert lit and (lit[-1] < 90 if position == "top" else lit[0] > 90), (what, position)
            heights[what, size] = lit[-1] - lit[0]
    assert heights["clip", "large"] > heights["clip", "normal"]
    assert heights["still", "large"] > heights["still", "normal"]


# --- the CLI ----------------------------------------------------------------------------


def _lines(tmp_path: Path) -> str:
    f = tmp_path / "lines.json"
    f.write_text(json.dumps([{"start": 10, "end": 12, "text": "Fixed"}]))
    return str(f)


def test_cli_draws_the_edited_lines(tmp_path, cut):  # noqa: F811
    res = _clip(tmp_path, "x", "--burn-subs", "--burn-lines", _lines(tmp_path),
                "--burn-size", "large", "--burn-position", "top")
    assert res.exit_code == 0, res.output
    assert [(c.start, c.text) for c in cut["burn_cues"]] == [(10, "Fixed")]
    assert cut["burn_style"] == BurnStyle("large", "top")


def test_cli_lines_of_ones_own_need_no_subtitles(tmp_path, cut, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli, "_local_sources", lambda *a, **k: pytest.fail("not asked for"))
    res = _clip(tmp_path, "--start", "10", "--end", "12", "--burn-subs", "--burn-lines",
                _lines(tmp_path))
    assert res.exit_code == 0, res.output
    assert [c.text for c in cut["burn_cues"]] == ["Fixed"] and cut["burn_style"] is None


@pytest.mark.parametrize("option", ["--burn-size=large", "--burn-position=top", "--burn-lines="])
def test_cli_refuses_them_without_burn_subs(tmp_path, cut, option):  # noqa: F811
    option += _lines(tmp_path) if option.endswith("=") else ""
    res = _clip(tmp_path, "x", option)
    assert res.exit_code == 2 and "Add --burn-subs" in res.output and "burn_cues" not in cut
    res = CliRunner().invoke(cli.app, ["--local", "clip.still", str(tmp_path / "movie.mkv"),
                                       "--at", "1", option])
    assert res.exit_code == 2


def test_cli_names_a_bad_file_of_lines(tmp_path, cut):  # noqa: F811
    res = _clip(tmp_path, "x", "--burn-subs", "--burn-lines", str(tmp_path / "none.srt"))
    assert res.exit_code == 2 and "No file of lines" in res.output and "burn_cues" not in cut


def test_cli_still_draws_them_too(tmp_path, monkeypatch):
    got = {}
    monkeypatch.setattr(cli, "has_picture", lambda _p: True)
    monkeypatch.setattr(cli, "save_still", lambda _v, _at, out, **kw: got.update(kw) or out)
    (tmp_path / "movie.mkv").write_bytes(b"")
    res = CliRunner().invoke(cli.app, [
        "--local", "clip.still", str(tmp_path / "movie.mkv"), "--at", "11", "--burn-subs",
        "--burn-lines", _lines(tmp_path), "--burn-size", "small"])
    assert res.exit_code == 0, res.output
    assert [c.text for c in got["burn_cues"]] == ["Fixed"]
    assert got["burn_style"] == BurnStyle("small")
