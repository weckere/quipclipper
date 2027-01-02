"""The crop (M20): the crop fields of POST /api/clip and /api/clip/still, clip.batch's
default, and the web app's crop box. The cropping itself is the engine's (tests/test_crop.py)."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from test_burn_subs import _cut
from test_cli_parity import AppTransport
from test_clip_cues import _client, _fake_cut, _source
from test_still import _save
from waits import PATIENCE

from quipclipper import cli
from quipclipper.crop import CROP_RATIOS, parse_crop
from quipclipper_web import clipmeta

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
NODE = shutil.which("node")
needs_frontend = pytest.mark.skipif(not (FRONTEND / "app.js").exists(),
                                    reason="web/frontend is not part of this source tree")
needs_node = pytest.mark.skipif(NODE is None, reason="no node to run the frontend's JavaScript")


def _post(client, body, picture=True):
    with patch("quipclipper_web.app.has_picture", return_value=picture):
        return _cut(client, {"start": 100.0, "end": 103.0, **body})


@pytest.mark.parametrize("extra,ext", [({}, "mp4"), ({"kind": "gif"}, "gif"),
                                       ({"kind": "gif", "lossless": True}, "gif")])
def test_a_crop_re_encodes_and_is_in_the_metadata(tmp_path, extra, ext):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _post(client, {"path": str(_source(media)), "crop": "9:16",
                                 "crop_at": "20,50", **extra})
    assert job["status"] == "done", job
    assert kw["crop"] == parse_crop("9:16", "20,50")
    assert ext == "gif" or kw["lossless"] is False
    (out,) = clips.rglob(f"*.{ext}")
    meta = clipmeta.read(out)
    assert (meta["crop"], meta["crop_at"]) == ("9:16", "20,50")


def test_it_goes_with_burned_in_subtitles(tmp_path):
    client, media, _clips = _client(tmp_path)
    _r, job, kw = _post(client, {"path": str(_source(media)), "crop": "1:1", "burn_subs": True})
    assert job["status"] == "done", job
    assert kw["crop"] and kw["burn_cues"]


def test_nothing_is_cropped_unasked(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _post(client, {"path": str(_source(media)), "lossless": True}, picture=False)
    assert job["status"] == "done", job
    assert kw["crop"] is None and kw["lossless"] is True
    (out,) = clips.rglob("*.mkv")
    assert "crop" not in clipmeta.read(out)


@pytest.mark.parametrize("extra,why", [
    ({"kind": "audio"}, "only applies to video"), ({"lossless": True}, "re-encodes"),
    ({"crop": "big"}, "must be a ratio"), ({"crop_at": "x"}, "position must be")])
def test_what_cannot_be_cropped_is_refused(tmp_path, extra, why):
    client, media, _clips = _client(tmp_path)
    r, _job, kw = _post(client, {"path": str(_source(media)), "crop": "1:1", **extra})
    assert r.status_code == 400 and why in r.json()["detail"] and kw is None


def test_a_source_with_no_video_is_refused_not_cut_as_audio(tmp_path):
    client, media, _clips = _client(tmp_path)
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    for body, picture in (({"path": str(talk)}, True), ({"path": str(_source(media))}, False),
                          ({"path": str(media / "book.epub") + "#seg=0"}, True)):
        r, _job, kw = _post(client, {**body, "crop": "1:1"}, picture)
        assert r.status_code == 400 and "nothing to crop" in r.json()["detail"], body
        assert r.json()["code"] == "no_video"
        assert kw is None


def test_a_still_takes_the_same_crop(tmp_path):
    client, media, clips = _client(tmp_path)
    body = {"path": str(_source(media)), "at": 1, "crop": "25,0,50,100"}
    _r, job, calls = _save(client, body)
    assert job["status"] == "done", job
    assert calls[0].kwargs["crop"] == parse_crop("25,0,50,100")
    (out,) = clips.rglob("*.png")
    assert clipmeta.read(out)["crop"] == "25,0,50,100"
    r, _job, calls = _save(client, {**body, "crop": "60,0,50,100"})
    assert r.status_code == 400 and not calls


def test_a_cropped_batch_re_encodes_by_default(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)
    row = {"path": str(_source(media)), "start": 100.0, "end": 103.0}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps([row])))
    with patch("quipclipper_web.app.cut_clip", side_effect=_fake_cut) as cut, \
            patch("quipclipper_web.app.has_picture", return_value=True):
        code = cli.main(["clip.batch", "--crop", "4:5"], transport=AppTransport(client))
    assert code == 0, capsys.readouterr()
    assert cut.call_args.kwargs["lossless"] is False and cut.call_args.kwargs["crop"]


def _batch(client, rows, monkeypatch, *args):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(rows)))
    with patch("quipclipper_web.app.cut_clip", side_effect=_fake_cut) as cut, \
            patch("quipclipper_web.app.has_picture", return_value=True):
        code = cli.main(["--json", "clip.batch", "--crop", "1:1", *args],
                        transport=AppTransport(client))
    return code, cut


@pytest.mark.parametrize("args", [(), ("--no-wait",)])
def test_a_cropped_batch_skips_what_has_no_video(tmp_path, capsys, monkeypatch, args):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    rows = [{"path": str(p), "start": 100.0, "end": 103.0} for p in (talk, _source(media))]
    code, _cut_mock = _batch(client, rows, monkeypatch, *args)
    out, err = capsys.readouterr()
    assert code == 0, err
    result = json.loads(out.splitlines()[-1])
    assert len(result["jobs"]) == 1
    (skipped,) = result["skipped"]
    assert skipped["path"] == str(talk) and "talk.mp3 has no video" in skipped["error"]
    assert "Skipped: talk.mp3 has no video" in err


def test_a_cropped_batch_of_audio_only_fails(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    code, cut = _batch(client, [{"path": str(talk), "start": 1, "end": 2}], monkeypatch)
    assert code == 2 and not cut.called
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "no_video"


def test_any_other_refusal_still_stops_the_batch(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)
    rows = [{"path": str(media / "gone.mkv"), "start": 1, "end": 2}]
    code, _cut_mock = _batch(client, rows, monkeypatch)
    assert code == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "not_found"


# --- the web app --------------------------------------------------------------------------


def _js() -> str:
    return (FRONTEND / "app.js").read_text()


def _function(name: str) -> str:
    m = re.search(rf"^(?:async )?function {name}\(.*?^}}", _js(), re.M | re.S)
    assert m, f"no function {name} in app.js"
    return m.group(0)


def _node(expression: str):
    """The value of ``expression`` with the crop box's own arithmetic in scope."""
    consts = re.findall(r"^const (?:CROP_MIN|cropRound|cropClamp) = .*$", _js(), re.M)
    assert len(consts) == 3
    code = "\n".join([*consts, *map(_function, ("cropBox", "cropMoved", "cropResized")),
                      f"console.log(JSON.stringify({expression}))"])
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=PATIENCE)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_frontend
@needs_node
def test_the_box_on_screen_is_the_one_the_server_cuts():
    cases = [(spec, at, frame) for spec in CROP_RATIOS for at in ([50, 50], [0, 100], [20, 70])
             for frame in ([1920, 1080], [1440, 1080], [1080, 1920])]
    boxes = _node(f"{json.dumps(cases)}.map(([m, at, f]) => cropBox(m, {{at}}, ...f))")
    for (spec, at, frame), box in zip(cases, boxes):
        want = parse_crop(spec, ",".join(map(str, at))).box(frame)
        got = [p * side / 100 for p, side in zip(box, (*frame, *frame))]
        assert got == pytest.approx(want, abs=2), (spec, at, frame)


@needs_frontend
@needs_node
def test_dragging_keeps_the_box_inside():
    mid = {"at": [50, 50], "rect": [10, 10, 80, 80]}
    moves = json.dumps(mid)
    # 9:16 in 16:9 leaves 68.4% of the width free: 34.2% to the right is the right edge.
    assert _node(f'cropMoved("9:16", {moves}, 1920, 1080, 17.1, 30).at') == [75, 50]
    assert _node(f'cropMoved("9:16", {moves}, 1920, 1080, 90, 0).at') == [100, 50]
    assert _node(f'cropMoved("custom", {moves}, 1920, 1080, 5, -50).rect') == [15, 0, 80, 80]
    assert _node(f'cropResized({moves}, "se", 50, -5).rect') == [10, 10, 90, 75]
    assert _node(f'cropResized({moves}, "nw", 200, -4).rect') == [80, 6, 10, 84]
    # What a drag gives, the server takes.
    for dx in range(-90, 90, 7):
        rect = _node(f'cropResized({moves}, "ne", {dx / 3}, {dx / 7}).rect')
        parse_crop(",".join(map(str, rect)))


@needs_frontend
def test_the_controls():
    html, js = (FRONTEND / "index.html").read_text(), _js()
    select = re.search(r'<select id="clip-crop">.*?</select>', html, re.S).group(0)
    assert re.findall(r'value="([^"]*)"', select) == ["", *CROP_RATIOS, "custom"]
    assert '<option value="" selected>Off</option>' in select
    assert '<span class="crop-opt video-only-opt">' in html
    assert '(kind === "video" ? { ...burnBody(burnSelection()), ...cropBody(), ...encodeBody() } : {})' in _function("makeClip")
    assert "...cropBody()" in _function("saveStill")
    assert 'wireExactLock("clip-exact", "clip-burn", "clip-crop")' in js
    assert "cropReset();" in _function("openItem")
    # A finger on the box drags it instead of scrolling the page.
    css = (FRONTEND / "styles.css").read_text()
    assert "touch-action: none" in re.search(r"^\.crop-box \{(.*?)^\}", css, re.M | re.S).group(1)


@needs_frontend
def test_the_batch_bars_offer_the_same_shapes():
    html, js = (FRONTEND / "index.html").read_text(), _js()
    for bar in ("search", "bm"):
        select = re.search(rf'<select id="{bar}-batch-crop">.*?</select>', html, re.S).group(0)
        assert re.findall(r'value="([^"]*)"', select) == ["", *CROP_RATIOS]
        assert '<option value="" selected>Off</option>' in select
    # It re-encodes, so it locks Exact.
    assert "`${prefix}-batch-burn`, `${prefix}-batch-crop`)" in _function("wireBatchBar")


_PAGE = """
const els = {};
const $ = (id) => (els[id] ??= /^clips-batch-(exact|burn|crop)/.test(id) ? null
  : { checked: false, value: "", textContent: "", options: [{ text: "Passthrough" }], selectedIndex: 0,
      heard: [], addEventListener(_type, fn) { this.heard.push(fn); }, querySelector: () => ({}),
      change(to) { Object.assign(this, to); this.onchange?.(); this.heard.forEach((fn) => fn()); } });
const CHAN_GROUPS = [], clipTemplateFrom = () => "", escapeHtml = (s) => s;
const setPassthroughAllowed = () => {};
"""


def _run_page(names: tuple[str, ...], script: str):
    """What ``script`` (the body of an async function) returns, run with app.js's functions
    ``names`` and a page of stand-in elements."""
    code = "\n".join([_PAGE, *map(_function, names),
                      f"(async () => {{ {script} }})().then((v) => console.log(JSON.stringify(v)));"])
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=PATIENCE)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_frontend
@needs_node
def test_a_batch_sends_its_crop_with_video_only():
    got = _run_page(("batchEncode", "batchOptions", "updateBatchSummary"), """
      $("bm-batch-crop").value = "9:16"; $("bm-batch-exact").checked = true;
      $("bm-batch-format").value = "lossless";
      const seen = () => { updateBatchSummary("bm"); const o = batchOptions("bm");
        return [o.kind, o.crop ?? null, o.lossless, $("bm-batch-summary").innerHTML.includes("Crop 9:16")]; };
      const video = seen(); $("bm-batch-audio").checked = true;
      return [video, seen(), batchOptions("clips").crop ?? null];""")
    assert got == [["video", "9:16", False, True], ["audio", None, True, False], None]


@needs_frontend
@needs_node
@pytest.mark.parametrize("rows,want", [
    (["a.mkv", "talk.mp3"], "1/1 exported ✓ — see the Clips library · 1 skipped: no video"),
    (["talk.mp3"], "1 skipped: no video"),
    (["a.mkv", "bad", "talk.mp3"], "1/1 exported ✓ — see the Clips library · "
                                   "1 failed to submit: bad file · 1 skipped: no video"),
    (["a.mkv"], "1/1 exported ✓ — see the Clips library")])
def test_a_batch_says_what_it_skipped_when_it_is_done(rows, want):
    assert _run_page(("pollBatch", "runBatchExport"), f"""
      globalThis.batchBoxes = () => {json.dumps(rows)};
      globalThis.postJSON = async (_url, path) => {{
        if (path === "talk.mp3") throw Object.assign(new Error("no video"), {{ code: "no_video" }});
        if (path === "bad") throw new Error("bad file");
        return {{ job_id: path }};
      }};
      globalThis.getJSON = async () => ({{ status: "done" }});
      await new Promise((done) => runBatchExport("bm", (cb) => cb, done));
      return $("bm-batch-status").textContent;""") == want
