"""Still frames (M20): POST /api/clip/still, how the clips library lists a picture, the CLI
against the app, and the web app's button. The picture itself is the engine's
(tests/test_still.py)."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from test_clip_cues import PROBE, _client, _no_tracks, _source
from waits import wait_job

from quipclipper import cli
from quipclipper_web import clipmeta
from test_cli_parity import AppTransport

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
needs_frontend = pytest.mark.skipif(not (FRONTEND / "app.js").exists(),
                                    reason="web/frontend is not part of this source tree")


def _fake_still(_src, _at, out, **_kw):
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(b"picture")
    return out


def _save(client, body, picture=True, save=_fake_still):
    """POST the still with a stand-in save: (the response, the finished job, save's calls)."""
    with patch("quipclipper_web.app.save_still", side_effect=save) as saved, \
            patch("quipclipper_web.app.has_picture", return_value=picture), \
            patch.object(clipmeta, "probe", return_value={**PROBE, "codec": None}), _no_tracks():
        r = client.post("/api/clip/still", json=body)
        job = wait_job(client, r.json()["job_id"]) if r.status_code == 200 else None
    return r, job, saved.call_args_list


def test_a_frame_lands_in_the_clips_library_with_its_metadata(tmp_path):
    client, media, clips = _client(tmp_path)
    src = _source(media)
    _r, job, calls = _save(client, {"path": str(src), "at": 101.5, "cue_text": "Make it so."})
    assert job["status"] == "done", job
    (out,) = clips.rglob("*.png")
    assert out.relative_to(clips).as_posix().startswith("Show S01E02/00-01-42_Make_it_so_")
    assert calls[0].args[:2] == (src, 101.5) and calls[0].kwargs == {"fmt": "png", "burn_cues": None, "burn_style": None, "crop": None, "resolution": None}
    meta = clipmeta.read(out)
    assert (meta["kind"], meta["origin"], meta["at"], meta["cue"]) == (
        "image", "still", 101.5, "Make it so.")
    assert meta["source"]["path"] == str(src)
    assert not {"cues", "line", "trim", "burned_subs"} & meta.keys()


def test_the_lines_search_reads_are_handed_over_to_draw(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, calls = _save(client, {"path": str(_source(media)), "at": 101.5, "format": "jpeg",
                                    "burn_subs": True})
    assert job["status"] == "done", job
    assert "Make it so." in [c.text for c in calls[0].kwargs["burn_cues"]]
    (out,) = clips.rglob("*.jpg")
    assert clipmeta.read(out)["burned_subs"] is True


def test_a_source_without_subtitles_fails_when_a_line_is_asked_for(tmp_path):
    client, media, clips = _client(tmp_path)
    _r, job, calls = _save(client, {"path": str(_source(media, subs=False)), "at": 1,
                                    "burn_subs": True})
    assert job["status"] == "failed" and "subtitles to draw" in job["error"]
    assert not calls and not list(clips.rglob("*.png"))


def test_a_source_with_no_video_is_refused(tmp_path):
    client, media, _clips = _client(tmp_path)
    talk = media / "talk.mp3"
    talk.write_bytes(b"")
    r, _job, _calls = _save(client, {"path": str(talk), "at": 1})
    assert r.status_code == 400 and "talk.mp3 has no video" in r.json()["detail"]
    r, _job, _calls = _save(client, {"path": str(_source(media)), "at": 1}, picture=False)
    assert r.status_code == 400 and "has no video" in r.json()["detail"]
    r, _job, calls = _save(client, {"path": str(media / "book.epub") + "#seg=0", "at": 1})
    assert r.status_code == 400 and "no video" in r.json()["detail"] and not calls


@pytest.mark.parametrize("body,status", [
    ({"at": -1}, 422), ({}, 422), ({"at": 1, "format": "gif"}, 422)])
def test_bad_requests(tmp_path, body, status):
    client, media, _clips = _client(tmp_path)
    r, _job, calls = _save(client, {"path": str(_source(media)), **body})
    assert r.status_code == status and not calls


def test_two_frames_of_one_second_at_once_get_two_names(tmp_path):
    client, media, clips = _client(tmp_path, QC_MAX_CONCURRENT_JOBS="2")
    body = {"path": str(_source(media)), "at": 5.0}
    both = threading.Barrier(2, timeout=300)  # neither writes until both have their name

    def save(*args, **kw):
        both.wait()
        return _fake_still(*args, **kw)

    with patch("quipclipper_web.app.save_still", side_effect=save), \
            patch("quipclipper_web.app.has_picture", return_value=True):
        ids = [client.post("/api/clip/still", json=body).json()["job_id"] for _ in range(2)]
        assert [wait_job(client, i)["status"] for i in ids] == ["done", "done"]
    assert len(list(clips.rglob("*.png"))) == 2


def test_the_clips_library_lists_a_picture_as_its_own_kind(tmp_path):
    client, _media, clips = _client(tmp_path)
    (clips / "a.png").write_bytes(b"picture")
    (clips / "b.mkv").write_bytes(b"clip")
    (entry,) = client.get("/api/clips", params={"kind": "image"}).json()["clips"]
    assert entry["name"] == "a.png" and entry["kind"] == "image"
    assert entry["flac_url"] is None and entry.get("link") is None
    r = client.get(entry["stream_url"])
    assert r.content == b"picture" and r.headers["content-type"] == "image/png"
    assert client.get("/api/clips/download/a.png", params={"as": "flac"}).status_code == 400


def test_round_trip_through_the_cli(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    client, media, clips = _client(tmp_path)
    with patch("quipclipper_web.app.save_still", side_effect=_fake_still), \
            patch("quipclipper_web.app.has_picture", return_value=True):
        code = cli.main(["clip.still", str(_source(media)), "--at", "5", "--format", "jpeg",
                         "--template", "frames/{timestamp}", "--out-dir", str(tmp_path / "got")],
                        transport=AppTransport(client))
    assert code == 0, capsys.readouterr()
    assert (clips / "frames" / "00-00-05.jpg").is_file()
    assert (tmp_path / "got" / "00-00-05.jpg").read_bytes() == b"picture"


@needs_frontend
def test_the_button_hides_for_audio_and_its_switch_is_the_clips():
    html, js = (FRONTEND / "index.html").read_text(), (FRONTEND / "app.js").read_text()
    assert '<span class="still-opt video-only-opt">' in html and 'id="still-btn"' in html
    body = js.split("async function saveStill()")[1].split("\n}\n")[0]
    assert "...burnBody(burnCues(scriptCues, at - 0.01, at + 0.01))" in body
    assert "playerTime()" in body
