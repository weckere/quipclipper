"""Subtitles burned into a video clip (M20): POST /api/clip's ``burn_subs`` and the web
app's switch. The burning itself is the engine's (tests/test_burn_subs.py)."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pytest
from test_clip_cues import PROBE, _client, _fake_cut, _no_tracks, _source
from waits import wait_job

from quipclipper_web import clipmeta

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
needs_frontend = pytest.mark.skipif(not (FRONTEND / "app.js").exists(),
                                    reason="web/frontend is not part of this source tree")


def _cut(client, body):
    """POST the clip with a stand-in cut: (the response, the finished job, cut_clip's kwargs)."""
    with patch("quipclipper_web.app.cut_clip", side_effect=_fake_cut) as cut, \
            patch.object(clipmeta, "probe", return_value=PROBE), _no_tracks():
        r = client.post("/api/clip", json=body)
        job = wait_job(client, r.json()["job_id"]) if r.status_code == 200 else None
    return r, job, cut.call_args.kwargs if cut.called else None


def test_the_lines_of_the_clip_are_burned_and_the_video_re_encoded(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media)), "start": 100.0, "end": 103.0,
                                "burn_subs": True})
    assert job["status"] == "done", job
    assert kw["lossless"] is False
    assert "Make it so." in [c.text for c in kw["burn_cues"]]
    (out,) = clips.rglob("*.mp4")
    assert clipmeta.read(out)["burned_subs"] is True


def test_nothing_is_burned_unasked(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media)), "start": 100.0, "end": 103.0,
                                "lossless": False})
    assert job["status"] == "done", job
    assert kw["burn_cues"] is None
    (out,) = clips.rglob("*.mp4")
    assert "burned_subs" not in clipmeta.read(out)


@pytest.mark.parametrize("extra", [{"kind": "audio"}, {"kind": "gif"}, {"lossless": True}])
def test_what_cannot_be_burned_is_refused(tmp_path, extra):
    client, media, _clips = _client(tmp_path)
    r, _job, kw = _cut(client, {"path": str(_source(media)), "start": 100.0, "end": 103.0,
                                "burn_subs": True, **extra})
    assert r.status_code == 400 and "burn_subs" in r.json()["detail"]
    assert kw is None


def test_a_file_without_subtitles_fails_the_job_and_says_why(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, kw = _cut(client, {"path": str(_source(media, subs=False)), "start": 100.0,
                                "end": 103.0, "burn_subs": True})
    assert job["status"] == "failed" and "subtitles to burn in" in job["error"]
    assert kw is None and not list(clips.rglob("*.mp4"))


@needs_frontend
def test_each_exact_switch_has_a_burn_switch_that_is_off():
    html = (FRONTEND / "index.html").read_text()
    for name in ("clip", "search-batch", "bm-batch"):
        assert f'id="{name}-exact"' in html
        (tag,) = re.findall(rf'<input id="{name}-burn"[^>]*>', html)
        assert "checked" not in tag


@needs_frontend
def test_the_web_app_burns_only_into_video():
    js = (FRONTEND / "app.js").read_text()
    assert '...(kind === "video" ? { ...burnBody(burnSelection()), ...cropBody(), ...encodeBody() } : {})' in js
    assert 'const burn = burnEl != null && burnEl.checked && kind === "video"' in js
