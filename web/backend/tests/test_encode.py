"""Output resolution, quality and the size estimate (M20): POST /api/clip and /api/clip/still,
GET /api/clip/estimate, clip.batch's default, and the web app's controls. The encoding and the
estimate are the engine's (tests/test_encode.py)."""

from __future__ import annotations

import io
import json
import re
from unittest.mock import patch

import pytest
from test_burn_subs import _cut
from test_cli_parity import AppTransport
from test_clip_cues import _client, _fake_cut, _source
from test_crop import FRONTEND, _function, _run_page, needs_frontend, needs_node
from test_still import _save

from quipclipper import cli
from quipclipper.clip import ClipRange
from quipclipper.crop import parse_crop
from quipclipper.encode import QUALITIES, RESOLUTIONS
from quipclipper.estimate import SizeEstimate
from quipclipper_web import clipmeta

LINE = {"start": 100.0, "end": 103.0}
SIZE = SizeEstimate(3_565_158, 7, 1280, 720)


@pytest.mark.parametrize("options", [{"resolution": "720p"}, {"quality": "compact"},
                                     {"resolution": "1080p", "quality": "sharp"}])
def test_they_re_encode_and_are_in_the_metadata(tmp_path, options):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media)), **LINE, **options})
    assert job["status"] == "done", job
    both = {"resolution": None, "quality": None, **options}
    assert kw["lossless"] is False and {k: kw[k] for k in both} == both
    (out,) = clips.rglob("*.mp4")
    meta = clipmeta.read(out)
    assert {k: meta[k] for k in both if k in meta} == options


def test_nothing_changes_unasked(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media)), **LINE, "lossless": True,
                                "resolution": "original"})
    assert job["status"] == "done", job
    assert kw["lossless"] is True and kw["quality"] is None
    (out,) = clips.rglob("*.mkv")
    assert "quality" not in clipmeta.read(out)


@pytest.mark.parametrize("extra,status,why", [
    ({"lossless": True}, 400, "re-encode the video"), ({"kind": "audio"}, 400, "only apply to"),
    ({"kind": "gif"}, 400, "480 pixels wide"), ({"quality": "best"}, 422, "pattern"),
    ({"resolution": "4k"}, 422, "pattern")])
def test_what_cannot_have_them_is_refused(tmp_path, extra, status, why):
    client, media, _clips = _client(tmp_path)
    r, _job, kw = _cut(client, {"path": str(_source(media)), **LINE, "quality": "sharp", **extra})
    assert r.status_code == status and why in r.text and kw is None


def test_an_audio_file_is_cut_as_audio_all_the_same(tmp_path):
    client, media, clips = _client(tmp_path)
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    _r, job, _kw = _cut(client, {"path": str(talk), **LINE, "quality": "sharp",
                                 "backend": "ffmpeg", "lossless": False})
    assert job["status"] == "done", job
    (out,) = clips.rglob("*.mp3")
    assert "quality" not in clipmeta.read(out)


def test_a_still_takes_the_resolution(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, calls = _save(client, {"path": str(_source(media)), "at": 1, "resolution": "720p"})
    assert job["status"] == "done", job
    assert calls[0].kwargs["resolution"] == "720p"
    (out,) = clips.rglob("*.png")
    assert clipmeta.read(out)["resolution"] == "720p"


# --- the estimate -----------------------------------------------------------------------


def _estimate(client, hw=False, **query):
    with patch("quipclipper_web.app.estimate_clip", return_value=SIZE) as made, \
            patch("quipclipper_web.app._vaapi_h264_available", return_value=hw):
        return client.get("/api/clip/estimate", params=query), made


def test_the_estimate_is_of_the_clip_the_same_options_make(tmp_path):
    client, media, _clips = _client(tmp_path)
    src = _source(media)
    r, made = _estimate(client, hw=True, path=str(src), **LINE, before=1, after=0.5,
                        audio_tracks=[1, 2], crop="9:16", crop_at="0,50", resolution="720p",
                        quality="sharp")
    assert r.status_code == 200, r.text
    assert r.json() == {"bytes": 3_565_158, "text": "about 3.4 MB", "seconds": 7, "width": 1280,
                        "height": 720}
    assert made.call_args.args == (src, ClipRange(99.0, 103.5))
    assert made.call_args.kwargs == {
        "crop": parse_crop("9:16", "0,50"), "resolution": "720p", "quality": "sharp",
        "audio_indices": [1, 2], "video_encoder": "h264_vaapi"}


def test_without_an_end_it_is_of_the_rest_of_the_file(tmp_path):
    client, media, _clips = _client(tmp_path)
    with patch("quipclipper_web.media.probe_duration", return_value=60.0):
        _r, made = _estimate(client, path=str(_source(media)), start=10)
    assert made.call_args.args[1] == ClipRange(8.0, 62.0)


def test_what_has_no_estimate_says_why(tmp_path):
    client, media, _clips = _client(tmp_path)
    src = str(_source(media))
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    for query, status, why in (
            ({"path": str(talk), **LINE}, 400, "no video"),
            ({"path": str(media / "gone.mkv"), **LINE}, 404, "Not found"),
            ({"path": "/etc/passwd", **LINE}, 403, "outside"),
            ({"path": src, "start": 5, "end": 4}, 400, "end must come after"),
            ({"path": src, **LINE, "crop": "big"}, 400, "must be a ratio"),
            ({"path": src, **LINE, "quality": "best"}, 422, "pattern"),
            ({"path": src, "start": "nan"}, 422, "start")):
        r, made = _estimate(client, **query)
        assert r.status_code == status and why in r.text, query
        assert not made.called
    # An empty file, for real: the engine's refusal comes through.
    r = client.get("/api/clip/estimate", params={"path": src, **LINE})
    assert r.status_code == 400 and "no video" in r.json()["detail"]


def test_a_stream_has_none_until_it_is_downloaded(tmp_path):
    client, _media, _clips = _client(tmp_path)
    store = "quipclipper_web.youtube_items.YouTubeStore"
    with patch(f"{store}.meta", return_value={}), patch(f"{store}.video_path", return_value=None):
        r, made = _estimate(client, path="yt:dQw4w9WgXcQ", **LINE)
    assert r.status_code == 400 and "until it is downloaded" in r.json()["detail"]
    assert not made.called


# --- the CLI against the app --------------------------------------------------------------


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)

    def go(*argv, rows=None):
        if rows is not None:
            monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(rows)))
        with patch("quipclipper_web.app.cut_clip", side_effect=_fake_cut) as cut, \
                patch("quipclipper_web.app.estimate_clip", return_value=SIZE) as made:
            code = cli.main(list(argv), transport=AppTransport(client))
        out, err = capsys.readouterr()
        assert code == 0, err
        return out, cut.call_args.kwargs if cut.called else None, made.call_args
    return go, str(_source(media))


def test_cli_estimate(run):
    go, src = run
    out, _cut_kw, made = go("clip.estimate", src, "--start", "100", "--end", "103",
                            "--audio-tracks", "0,1", "--resolution", "720p")
    assert out.strip() == "about 3.4 MB, 1280x720, 7 s"
    assert made.args[1] == ClipRange(98.0, 105.0) and made.kwargs["audio_indices"] == [0, 1]


@pytest.mark.parametrize("args,lossless", [
    (("--quality", "compact"), False), (("--resolution", "720p"), False),
    (("--resolution", "original"), True), ((), True)])
def test_a_batch_re_encodes_when_they_ask_for_it(run, args, lossless):
    go, src = run
    _out, kw, _made = go("clip.batch", *args, rows=[{"path": src, **LINE}])
    assert kw["lossless"] is lossless


def test_clip_sends_them(run):
    go, src = run
    _out, kw, _made = go("clip", "-v", src, "--start", "100", "--end", "103",
                         "--resolution", "1080p", "--quality", "sharp")
    assert (kw["resolution"], kw["quality"], kw["lossless"]) == ("1080p", "sharp", False)


# --- the web app --------------------------------------------------------------------------


@needs_frontend
def test_the_controls_offer_what_the_server_takes():
    html = (FRONTEND / "index.html").read_text()
    for bar in ("clip-", "search-batch-", "bm-batch-"):  # the workspace and the batch bars
        for control, names, default in (("resolution", RESOLUTIONS, "original"),
                                        ("quality", QUALITIES, "balanced")):
            select = re.search(rf'<select id="{bar}{control}">.*?</select>', html, re.S).group(0)
            assert re.findall(r'value="([^"]*)"', select) == list(names)
            assert f'<option value="{default}" selected>' in select
    assert "...encodeBody() } : {})" in _function("makeClip")
    assert "...encodeBody({ still: true })" in _function("saveStill")
    assert "encodeDraw();" in _function("wfOnSelection")


_STATE = """
  globalThis.currentItem = { path: "/m/a b.mkv", audioOnly: false };
  globalThis.chan = "whole"; globalThis.getSelectedChan = () => chan;
  $("clip-exact").checked = true;
  $("clip-resolution").value = "original"; $("clip-quality").value = "balanced";
"""


@needs_frontend
@needs_node
def test_only_a_changed_choice_is_sent_and_only_for_a_re_encode():
    got = _run_page(("encodeOn", "encodeBody"), _STATE + """
      const seen = [encodeBody()];
      $("clip-resolution").value = "720p"; $("clip-quality").value = "sharp";
      seen.push(encodeBody(), encodeBody({ still: true }));
      $("clip-exact").checked = false; seen.push(encodeBody());
      $("clip-exact").checked = true; $("clip-audio-only").checked = true; seen.push(encodeBody());
      $("clip-audio-only").checked = false; chan = "center"; seen.push(encodeBody());
      chan = "whole"; currentItem.audioOnly = true; seen.push(encodeBody());
      return seen;""")
    assert got == [{}, {"resolution": "720p", "quality": "sharp"}, {"resolution": "720p"},
                   {}, {}, {}, {}]


@needs_frontend
@needs_node
def test_the_size_is_asked_for_once_things_settle_and_an_old_answer_is_dropped():
    got = _run_page(("encodeOn", "encodeBody", "encodeDraw"), _STATE + """
      globalThis.SIZE_DELAY = 0; globalThis.sizeTimer = null; globalThis.sizeAsked = "";
      globalThis.wfAnchor = () => sel; globalThis.sel = [1, 2];
      globalThis.wireRange = (start, end) => ({ start, end, before: 0, after: 0 });
      globalThis.cropBody = () => ({}); globalThis.getSelectedAudio = () => 1;
      const timers = [], asked = [], text = () => $("clip-size").textContent;
      globalThis.setTimeout = (fn) => timers.push(fn); globalThis.clearTimeout = () => { timers.length = 0; };
      const answers = [];
      globalThis.getJSON = (url) => { asked.push(url); return new Promise((ok, no) => answers.push([ok, no])); };
      const size = (t) => ({ text: t, width: 1280, height: 720 });
      encodeDraw(); encodeDraw(); sel = [1, 3]; encodeDraw();
      const waiting = timers.length;
      const first = timers[0]();
      $("clip-quality").value = "compact"; encodeDraw();
      const second = timers[0]();
      answers[1][0](size("about 2 MB")); await second;
      answers[0][0](size("about 9 MB")); await first;
      const shown = text();
      sel = [1, 4]; encodeDraw(); const third = timers[0](); answers[2][1](new Error("no")); await third;
      const failed = text();
      $("clip-size").textContent = "about 1 MB"; currentItem.streamed = true; encodeDraw();
      const streamed = [text(), $("encode-opts").hidden];
      $("clip-exact").checked = false; encodeDraw();
      return [waiting, asked, shown, failed, streamed, $("encode-opts").hidden];""")
    assert got == [
        1, ["/api/clip/estimate?path=%2Fm%2Fa+b.mkv&start=1&end=3&before=0&after=0&audio_tracks=1",
            "/api/clip/estimate?path=%2Fm%2Fa+b.mkv&start=1&end=3&before=0&after=0"
            "&quality=compact&audio_tracks=1",
            "/api/clip/estimate?path=%2Fm%2Fa+b.mkv&start=1&end=4&before=0&after=0"
            "&quality=compact&audio_tracks=1"],
        "about 2 MB, 1280×720", "", ["", False], True]


_BATCH = ("batchBurnLook", "batchEncode", "batchOptions", "updateBatchSummary", "wireExactLock",
          "wireBatchBar")


@needs_frontend
@needs_node
@pytest.mark.parametrize("bar", ["search", "bm"])
def test_a_batch_sends_its_resolution_and_quality_with_a_re_encode_only(bar):
    got = _run_page(_BATCH, f"""
      const c = (name) => $("{bar}-batch-" + name);
      c("burn").type = "checkbox"; c("burn-size").value = "normal"; c("burn-position").value = "bottom";
      c("resolution").value = "original"; c("quality").value = "balanced"; c("format").value = "lossless";
      wireBatchBar("{bar}");
      const seen = () => {{ updateBatchSummary("{bar}"); const o = batchOptions("{bar}");
        const chips = [...c("summary").innerHTML.matchAll(/>([^<]+)</g)].map((m) => m[1]);
        return [c("encode").hidden, o.lossless, o.resolution ?? null, o.quality ?? null,
                chips.filter((t) => /^(\\d+p|Quality .*)$/.test(t)).join(", ")]; }};
      const steps = [seen()];
      const step = (name, to) => {{ c(name).change(to); steps.push(seen()); }};
      step("exact", {{ checked: true }});
      step("resolution", {{ value: "720p" }});
      step("quality", {{ value: "compact" }});
      step("audio", {{ checked: true }});
      step("audio", {{ checked: false }});
      step("exact", {{ checked: false }});
      step("crop", {{ value: "9:16" }});
      step("crop", {{ value: "" }});
      step("burn", {{ checked: true }});
      step("burn", {{ checked: false }});
      return steps;""")
    both = [False, False, "720p", "compact", "720p, Quality compact"]
    neither = [True, True, None, None, ""]
    assert got == [
        neither,
        [False, False, None, None, ""],  # the usual isn't sent
        [False, False, "720p", None, "720p"],
        both,
        neither,  # Audio only
        both,
        neither,  # a stream copy: the server refuses them
        both, neither,  # Crop turns Exact on, and back off
        both, neither]  # so does Burn in subtitles


@needs_frontend
@needs_node
def test_the_clips_bar_has_neither():
    got = _run_page(_BATCH, """
      wireBatchBar("clips"); updateBatchSummary("clips"); return batchOptions("clips");""")
    assert not {"resolution", "quality"} & got.keys()
