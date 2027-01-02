"""Burned-in lines edited, sized and placed for one export (M20): the burn_* fields of POST
/api/clip and /api/clip/still, the CLI against the app, and the web app's fields. The drawing
itself is the engine's (tests/test_burn_style.py)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from test_burn_subs import _cut
from test_cli_parity import AppTransport
from test_clip_cues import EXPECTED, _client, _fake_cut, _source
from test_crop import _run_page
from test_still import _fake_still, _save
from waits import PATIENCE

from quipclipper import cli
from quipclipper.burn import BURN_POSITIONS, BURN_SIZES, BurnStyle
from quipclipper_web import clipmeta

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
NODE = shutil.which("node")
needs_frontend = pytest.mark.skipif(not (FRONTEND / "app.js").exists(),
                                    reason="web/frontend is not part of this source tree")
needs_node = pytest.mark.skipif(NODE is None, reason="no node to run the frontend's JavaScript")

SPAN = {"start": 100.0, "end": 103.0, "before": 2.0, "after": 1.5}  # test_clip_cues' cut
LINES = [{"start": 100, "end": 103, "text": "Make it so!"}, {"start": 99, "end": 100.5, "text": " "}]
LOOK = {"burn_subs": True, "burn_size": "large", "burn_position": "top"}


def test_a_clip_shows_the_edited_lines_and_says_so(tmp_path):
    client, media, clips = _client(tmp_path)
    src = _source(media)
    before = {p: p.read_bytes() for p in media.rglob("*") if p.is_file()}
    _r, job, kw = _cut(client, {"path": str(src), **SPAN, **LOOK, "burn_lines": LINES})
    assert job["status"] == "done", job
    assert [(c.start, c.end, c.text) for c in kw["burn_cues"]] == [
        (100, 103, "Make it so!"), (99, 100.5, " ")]
    assert kw["burn_style"] == BurnStyle("large", "top") and kw["lossless"] is False
    (out,) = clips.rglob("*.mp4")
    meta = clipmeta.read(out)
    assert (meta["burned_subs"], meta["burn_size"], meta["burn_position"]) == (True, "large", "top")
    assert meta["burned_lines"] == [{"start": 2.0, "end": 5.0, "text": "Make it so!"}]
    assert meta["cues"] == EXPECTED  # the file's own lines
    assert before == {p: p.read_bytes() for p in media.rglob("*") if p.is_file()}


def test_nothing_new_is_asked_for_or_recorded_by_default(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media)), **SPAN, "burn_subs": True})
    assert job["status"] == "done", job
    assert kw["burn_style"] is None and "Make it so." in [c.text for c in kw["burn_cues"]]
    (out,) = clips.rglob("*.mp4")
    assert not {"burn_size", "burn_position", "burned_lines"} & clipmeta.read(out).keys()


def test_a_file_without_subtitles_can_show_the_requests_lines(tmp_path):
    client, media, _clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media, subs=False)), **SPAN,
                                "burn_subs": True, "burn_lines": LINES})
    assert job["status"] == "done", job
    assert kw["burn_cues"][0].text == "Make it so!"


@pytest.mark.parametrize("extra,status", [
    ({"burn_size": "large"}, 400), ({"burn_position": "top"}, 400), ({"burn_lines": LINES}, 400),
    ({"burn_subs": True, "burn_size": "huge"}, 422),
    ({"burn_subs": True, "burn_position": "left"}, 422),
    ({"burn_subs": True, "burn_lines": []}, 422),
    ({"burn_subs": True, "burn_lines": [{"start": -1, "end": 2, "text": "x"}]}, 422)])
def test_bad_requests(tmp_path, extra, status):
    client, media, _clips = _client(tmp_path)
    src = str(_source(media))
    r, _job, kw = _cut(client, {"path": src, **SPAN, **extra})
    assert r.status_code == status and kw is None
    r, _job, calls = _save(client, {"path": src, "at": 101, **extra})
    assert r.status_code == status and not calls
    if status == 400:
        assert "burn_subs true" in r.json()["detail"]


def test_an_audio_file_is_cut_as_audio_all_the_same(tmp_path):
    client, media, clips = _client(tmp_path)
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    _r, job, kw = _cut(client, {"path": str(talk), **SPAN, **LOOK, "burn_lines": LINES})
    assert job["status"] == "done", job
    assert kw["kind"] == "audio" and not kw.get("burn_cues")
    (out,) = [p for p in clips.rglob("*") if p.is_file() and not p.name.endswith(".json")]
    assert not {"burned_subs", "burn_size", "burned_lines"} & (clipmeta.read(out) or {}).keys()


def test_a_still_shows_them_too(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, calls = _save(client, {"path": str(_source(media)), "at": 101.5, **LOOK,
                                    "burn_lines": LINES})
    assert job["status"] == "done", job
    assert [c.text for c in calls[0].kwargs["burn_cues"]] == ["Make it so!", " "]
    assert calls[0].kwargs["burn_style"] == BurnStyle("large", "top")
    (out,) = clips.rglob("*.png")
    meta = clipmeta.read(out)
    assert meta["burned_lines"] == [{"text": "Make it so!"}] and meta["burn_size"] == "large"


@pytest.mark.parametrize("command", ["clip.create", "clip.still"])
def test_round_trip_through_the_cli(tmp_path, capsys, monkeypatch, command):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)
    src = str(_source(media))
    lines = tmp_path / "lines.vtt"
    lines.write_text("WEBVTT\n\n01:40.000 --> 01:43.000\nMake it\nso, please.\n")
    args = (["clip.create", "-v", src, "--start", "100", "--end", "103"]
            if command == "clip.create" else ["clip.still", src, "--at", "101"])
    with patch("quipclipper_web.app.cut_clip", side_effect=_fake_cut) as cut, \
            patch("quipclipper_web.app.has_picture", return_value=True), \
            patch("quipclipper_web.app.save_still", side_effect=_fake_still) as still:
        code = cli.main([*args, "--burn-subs", "--burn-lines", str(lines), "--burn-position",
                         "top"], transport=AppTransport(client))
    assert code == 0, capsys.readouterr()
    kw = (cut if command == "clip.create" else still).call_args.kwargs
    assert [(c.start, c.text) for c in kw["burn_cues"]] == [(100, "Make it\nso, please.")]
    assert kw["burn_style"] == BurnStyle(position="top")


def test_the_script_the_cli_prints_can_be_edited_and_drawn(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, _clips = _client(tmp_path)
    src, transport = str(_source(media)), AppTransport(client)
    assert cli.main(["--json", "item.script", src], transport=transport) == 0
    lines = tmp_path / "lines.json"
    lines.write_text(capsys.readouterr().out.replace("Make it so.", "Make it so & go."))
    with patch("quipclipper_web.app.cut_clip", side_effect=_fake_cut) as cut:
        code = cli.main(["clip", "-v", src, "--start", "100", "--end", "103", "--burn-subs",
                         "--burn-lines", str(lines)], transport=transport)
    assert code == 0, capsys.readouterr()
    assert [c.text for c in cut.call_args.kwargs["burn_cues"]] == [
        "Ends at the cut.", "Before.", "Make it so & go.", "Later.", "Outside."]


# --- the web app --------------------------------------------------------------------------


def _js() -> str:
    return (FRONTEND / "app.js").read_text()


def _function(name: str) -> str:
    m = re.search(rf"^(?:async )?function {name}\(.*?^}}", _js(), re.M | re.S)
    assert m, f"no function {name} in app.js"
    return m.group(0)


def _bodies(edits: dict, size="normal", position="bottom", on=True) -> list[dict]:
    """The burn fields for the lines on screen in 98-104.5 s, and for a frame at 101 s."""
    consts = re.findall(r"^const (?:burnEdits|burnKey) = .*$", _js(), re.M)
    assert len(consts) == 2
    cues = [{"start": 0, "end": 99, "text": "Start of video", "synthetic": True},
            {"start": 90, "end": 98, "text": "Ends at the cut."},
            {"start": 99, "end": 100.5, "text": "Before."},
            {"start": 100, "end": 103, "text": "Make it so."},
            {"start": 100, "end": 103, "text": "Make it so."},
            {"start": 110, "end": 112, "text": "Outside."}]
    controls = {"clip-burn": {"checked": on}, "burn-size": {"value": size},
                "burn-position": {"value": position}}
    code = "\n".join([
        f"const controls = {json.dumps(controls)}; const $ = (id) => controls[id];", *consts,
        _function("burnCues"), _function("burnBody"), f"const cues = {json.dumps(cues)};",
        f"for (const [text, to] of Object.entries({json.dumps(edits)}))",
        "  burnEdits.set(burnKey(cues.find((c) => c.text === text)), to);",
        "console.log(JSON.stringify([[98, 104.5], [100.99, 101.01]]"
        ".map(([a, b]) => burnBody(burnCues(cues, a, b)))))"])
    out = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=PATIENCE)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@needs_frontend
@needs_node
def test_the_request_names_only_what_was_changed():
    assert _bodies({}) == [{"burn_subs": True}] * 2
    assert _bodies({"Before.": "x"}, size="large", on=False) == [{}, {}]
    assert _bodies({"Outside.": "x"}, "small", "top") == [
        {"burn_subs": True, "burn_size": "small", "burn_position": "top"}] * 2
    clip, still = _bodies({"Before.": ""})  # an emptied line is left out by the server
    assert clip["burn_lines"] == [{"start": 99, "end": 100.5, "text": ""},
                                  {"start": 100, "end": 103, "text": "Make it so."}]
    assert "burn_lines" not in still  # the edited line isn't on that frame


@needs_frontend
def test_the_controls():
    html = (FRONTEND / "index.html").read_text()
    for bar in ("", "search-batch-", "bm-batch-"):  # the workspace and the batch bars
        for control, known, usual in (("burn-size", BURN_SIZES, "normal"),
                                      ("burn-position", BURN_POSITIONS, "bottom")):
            select = re.search(rf'<select id="{bar}{control}".*?</select>', html, re.S).group(0)
            assert re.findall(r'value="([^"]*)"', select) == list(known)
            assert f'value="{usual}" selected' in select
    assert re.search(r'<div id="burn-opts"[^>]* hidden>', html)
    assert "burnEdits.clear();" in _function("openItem")  # edits are one file's
    assert "burnDraw();" in _function("wfOnSelection")
    assert "burnDraw();" in _function("loadScript")


_BATCH = ("batchBurnLook", "batchEncode", "batchOptions", "updateBatchSummary", "wireExactLock", "wireBatchBar")


@needs_frontend
@needs_node
@pytest.mark.parametrize("bar", ["search", "bm"])
def test_a_batch_sends_the_size_and_position_of_its_burned_in_lines(bar):
    got = _run_page(_BATCH, f"""
      const c = (name) => $("{bar}-batch-" + name);
      c("burn").type = "checkbox"; c("burn-size").value = "normal"; c("burn-position").value = "bottom";
      wireBatchBar("{bar}");
      const seen = () => {{ updateBatchSummary("{bar}"); const o = batchOptions("{bar}");
        return [c("burn-look").hidden, o.burn_subs, o.burn_size ?? null, o.burn_position ?? null,
                /Text [^<]*/.exec(c("summary").innerHTML)?.[0] ?? null]; }};
      const steps = [seen()];
      const step = (name, to) => {{ c(name).change(to); steps.push(seen()); }};
      step("burn", {{ checked: true }});
      step("burn-size", {{ value: "large" }});
      step("burn-position", {{ value: "top" }});
      step("audio", {{ checked: true }});
      step("audio", {{ checked: false }});
      step("burn", {{ checked: false }});
      return steps;""")
    assert got == [
        [True, False, None, None, None],
        [False, True, None, None, None],
        [False, True, "large", None, "Text large"],
        [False, True, "large", "top", "Text large, top"],
        [True, False, None, None, None],  # Audio only: nothing to draw into
        [False, True, "large", "top", "Text large, top"],
        [True, False, None, None, None]]  # the server refuses them without burn_subs


@needs_frontend
@needs_node
def test_the_clips_bar_works_without_them():
    got = _run_page(_BATCH, """
      wireBatchBar("clips"); updateBatchSummary("clips"); return batchOptions("clips");""")
    assert got["burn_subs"] is False and not {"burn_size", "burn_position"} & got.keys()
