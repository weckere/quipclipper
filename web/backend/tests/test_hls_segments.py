"""The player's HLS stream (D-149): a VOD playlist over the whole file, laid through the
keyframe at or before the line, whose fMP4 segments are cut when the player asks.

Deterministic: ffprobe and ffmpeg are fakes, except in the end-to-end test, which makes
its own small film with ffmpeg's built-in encoders and skips when there is no ffmpeg."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from quipclipper_web import hls_segments, start_links
from quipclipper_web.app import create_app
from quipclipper_web.config import Settings
from waits import PATIENCE

KEYFRAMES = [i * 4.0 for i in range(151)]      # a keyframe every 4 s of a 600 s film


def _listing(*streams: dict, duration="600.000") -> str:
    return json.dumps({"format": {"duration": duration, "start_time": "0.000"},
                       "streams": list(streams)})


FILM = _listing(
    {"index": 0, "codec_type": "video", "codec_name": "h264"},
    {"index": 1, "codec_type": "audio", "codec_name": "eac3", "sample_rate": "48000",
     "start_time": "0.000"},
    {"index": 2, "codec_type": "subtitle", "codec_name": "subrip"},
    {"index": 3, "codec_type": "audio", "codec_name": "ac3", "sample_rate": "44100",
     "start_time": "0.000"},
)


class FakeProbe:
    """subprocess.run for ffprobe: the stream listing, or the keyframes in an interval."""

    def __init__(self, listing: str = FILM, keyframes=KEYFRAMES):
        self.listing, self.keyframes = listing, keyframes

    def __call__(self, cmd, **_kw):
        if "-read_intervals" in cmd:
            lo, hi = (float(x) for x in cmd[cmd.index("-read_intervals") + 1].split("%"))
            rows = [f"{k:.6f},K__," for k in self.keyframes if lo <= k <= hi]
            return SimpleNamespace(returncode=0, stdout="\n".join(rows) + "\n", stderr="")
        return SimpleNamespace(returncode=0, stdout=self.listing, stderr="")


def _box(kind: bytes, body: bytes = b"") -> bytes:
    return struct.pack(">I4s", 8 + len(body), kind) + body


INIT = _box(b"ftyp", b"isom") + _box(b"moov", b"tracks")


class FakeProc:
    def __init__(self, rc: int, err: bytes):
        self.returncode, self._rc, self._err = None, rc, err

    async def communicate(self):
        self.returncode = self._rc
        return None, self._err

    async def wait(self):
        return self.returncode

    def kill(self):  # pragma: no cover - only on a timeout
        self.returncode = -9


class FakeFfmpeg:
    """asyncio.create_subprocess_exec: records each cut and writes an fMP4 naming it."""

    def __init__(self, rc: int = 0, err: bytes = b""):
        self.cmds: list[list[str]] = []
        self.rc, self.err = rc, err

    async def __call__(self, *cmd, stdout=None, **_kw):
        self.cmds.append(list(cmd))
        if self.rc == 0:
            n = str(len(self.cmds)).encode()
            stdout.write(INIT + _box(b"moof", n) + _box(b"mdat", b"media" + n))
        return FakeProc(self.rc, self.err)


@pytest.fixture
def env(tmp_path, monkeypatch):
    media = tmp_path / "media"
    media.mkdir()
    film = media / "Film (2001).mkv"
    film.write_bytes(b"")
    probe = FakeProbe()
    monkeypatch.setattr(hls_segments, "_run", probe)
    monkeypatch.setattr(start_links, "_run", probe)
    ff = FakeFfmpeg()
    monkeypatch.setattr("asyncio.create_subprocess_exec", ff)
    settings = Settings.from_env({"QC_MEDIA_ROOTS": str(media), "QC_CLIPS_DIR": str(tmp_path),
                                  "QC_STATE_DIR": str(tmp_path / "state")})
    c = TestClient(create_app(settings))
    c.headers["X-Quipclipper"] = "1"
    return SimpleNamespace(c=c, film=film, ff=ff, settings=settings, probe=probe)


def _playlist(env, **params) -> str:
    r = env.c.get("/api/media/hls", params={"path": str(env.film), **params})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/vnd.apple.mpegurl"
    return r.text


def _uris(text: str) -> list[str]:
    return [x for x in text.splitlines() if x and not x.startswith("#")]


def _arg(cmd: list[str], flag: str, nth: int = 0) -> str:
    at = [i for i, a in enumerate(cmd) if a == flag][nth]
    return cmd[at + 1]


# --- the playlist ----------------------------------------------------------------------


def test_the_playlist_is_the_whole_file_from_the_keyframe_before_the_line(env):
    text = _playlist(env, start=2613.9 - 2300)          # 313.9 s: keyframe at 312
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in text and text.rstrip().endswith("#EXT-X-ENDLIST")
    assert "#EXT-X-START:TIME-OFFSET=312.000,PRECISE=YES" in text
    lens = [float(x.split(":")[1].rstrip(",")) for x in text.splitlines()
            if x.startswith("#EXTINF:")]
    assert round(sum(lens), 3) == 600.0                  # the film's whole length, at once
    uris = _uris(text)
    token = uris[0].split("/")[4]
    assert f'#EXT-X-MAP:URI="/api/media/hls/{token}/init.mp4"' in text
    # One segment begins exactly at the start point.
    bounds = hls_segments.Plan(path="", duration=600, offset=0, video=0, video_codec="h264",
                               audio=1, audio_start=0, rate=48000, venc=0, hw=False,
                               pan=None, start=312.0).bounds()
    assert 312.0 in bounds and len(uris) == len(bounds) - 1
    assert env.ff.cmds == []                             # nothing is cut before it's asked for


def test_a_reencoded_stream_starts_at_the_line_itself(env):
    text = _playlist(env, start=313.9, venc=1)
    assert "#EXT-X-START:TIME-OFFSET=313.900,PRECISE=YES" in text


def test_the_token_separates_selections_and_starts(env):
    a = _uris(_playlist(env, audio=0))[0]
    b = _uris(_playlist(env, audio=1))[0]
    c = _uris(_playlist(env, audio=0, start=100))[0]
    d = _uris(_playlist(env, audio=0, start=101))[0]     # the same keyframe (100): reused
    assert len({a.split("/")[4], b.split("/")[4], c.split("/")[4]}) == 3
    assert c.split("/")[4] == d.split("/")[4]


def test_outside_the_roots_and_missing_files(env, tmp_path):
    assert env.c.get("/api/media/hls", params={"path": "/etc/passwd"}).status_code == 403
    r = env.c.get("/api/media/hls", params={"path": str(env.film.parent / "nope.mkv")})
    assert r.status_code == 404
    assert env.c.get("/api/media/hls/0123456789abcdef/00000.m4s").status_code == 404


# --- the segments ----------------------------------------------------------------------


def test_a_segment_is_cut_once_and_writes_the_init(env):
    uris = _uris(_playlist(env, start=313.9))
    j = 32                                               # [312, 322): keyframes 312, 320
    r = env.c.get(uris[j])
    assert r.status_code == 200 and r.content == _box(b"moof", b"1") + _box(b"mdat", b"media1")
    init = env.c.get(uris[0].rsplit("/", 1)[0] + "/init.mp4")
    assert init.status_code == 200 and init.content == INIT
    cmd = env.ff.cmds[0]
    assert _arg(cmd, "-c:v") == "copy" and "-copyts" in cmd
    assert _arg(cmd, "-bsf:v") == r"noise=drop=lt(pts*tb\,311.999500)+gte(pts*tb\,319.999500)"
    assert _arg(cmd, "-bsf:a") == _arg(cmd, "-bsf:v")    # the audio is cut where the video is
    assert _arg(cmd, "-use_editlist") == "0" and _arg(cmd, "-output_ts_offset") == "10"
    assert ["-map", "0:0", "-map", "0:1"] == cmd[cmd.index("-map"):cmd.index("-map") + 4]
    # Asked again: from the disk, no new cut for it.
    assert env.c.get(uris[j]).content == r.content and _cuts(env).count(312.0) == 1


def test_the_audio_is_decoded_from_its_frame_grid_before_the_cut(env):
    uris = _uris(_playlist(env, start=313.9))
    env.c.get(uris[32])
    seek = float(_arg(env.ff.cmds[0], "-ss"))
    frame = 1024 / 48000
    assert 312.0 - hls_segments.PAD - frame < seek <= 312.0 - hls_segments.PAD
    assert abs(seek / frame - round(seek / frame)) < 1e-3    # on the audio's frame grid (µs)
    assert float(_arg(env.ff.cmds[0], "-to")) == pytest.approx(320.0 + hls_segments.PAD)


def _cuts(env) -> list[float]:
    """Where each cut so far began (its c0), in the order they started."""
    return [round(float(_arg(c, "-bsf:v").split("\\,")[1].split(")")[0]) + 0.0005, 3)
            for c in env.ff.cmds]


def test_the_next_segments_are_cut_once_whoever_asks_first(env):
    # The player asks for the next segments while they are cut ahead (PREFETCH): in
    # whichever order the two meet, each is cut once and served from the one cut.
    assert hls_segments.PREFETCH >= 2
    uris = _uris(_playlist(env, start=313.9))
    bodies = [env.c.get(uris[j]).content for j in (32, 33, 34)]
    cuts = _cuts(env)
    assert [cuts.count(t) for t in (312.0, 320.0, 332.0)] == [1, 1, 1]  # keyframe cuts
    assert len(set(bodies)) == 3


def test_a_reencode_cuts_on_the_grid_itself(env):
    uris = _uris(_playlist(env, start=313.9, venc=1))
    j = int(uris.index(next(u for u in uris if u.endswith("/00032.m4s"))))
    env.c.get(uris[j])
    cmd = env.ff.cmds[0]
    assert _arg(cmd, "-c:v") == "libx264"
    assert _arg(cmd, "-vf") == "trim=start=313.900000:end=323.900000"
    assert "-bsf:v" not in cmd


def test_the_selected_audio_stream_and_a_stale_one(env):
    env.c.get(_uris(_playlist(env, audio=1))[0])
    cmd = env.ff.cmds[0]
    assert "0:3" in cmd and _arg(cmd, "-ar") == "44100"  # a:1 is stream 3, at its rate
    env.ff.cmds.clear()
    env.c.get(_uris(_playlist(env, audio=5))[0])         # past the last: video only
    cmd = env.ff.cmds[0]
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-map"] == ["0:0"]
    assert "-c:a" not in cmd


def test_a_channel_subset_pans_and_keeps_its_layout(env, monkeypatch):
    monkeypatch.setattr("quipclipper_web.app._live_pan_filter",
                        lambda *_a: "pan=mono|c0=c2")
    env.c.get(_uris(_playlist(env, chan="center"))[0])
    cmd = env.ff.cmds[0]
    assert _arg(cmd, "-filter:a") == "pan=mono|c0=c2" and "-ac" not in cmd


def test_ffmpeg_failing_is_reported_and_tried_again(env):
    env.ff.rc, env.ff.err = 1, b"noise\nStream map '0:9' matches no streams.\n"
    uris = _uris(_playlist(env))
    r = env.c.get(uris[3])
    assert r.status_code == 502 and "matches no streams" in r.json()["detail"]
    env.ff.rc = 0
    assert env.c.get(uris[3]).status_code == 200


def test_two_grid_points_in_one_gop_make_an_empty_segment(env):
    env.probe.keyframes = [0.0, 100.0, 125.0]            # one GOP from 100 s to 125 s
    uris = _uris(_playlist(env, start=100))
    r = env.c.get(uris[11])                              # [110, 120): inside the GOP
    assert r.status_code == 200 and r.content == b""
    assert env.c.get(uris[0].rsplit("/", 1)[0] + "/init.mp4").content == INIT


def test_a_stream_outlives_a_restart(env):
    uris = _uris(_playlist(env, start=313.9))
    again = TestClient(create_app(env.settings))         # the playlist was made before it
    assert again.get(uris[31]).status_code == 200


def test_cut_points_of_a_copied_stream_follow_the_keyframes():
    plan = hls_segments.Plan(path="/f.mkv", duration=600, offset=0, video=0,
                             video_codec="h264", audio=1, audio_start=0, rate=48000,
                             venc=0, hw=False, pan=None, start=312.0)

    class Cuts:
        def segment(self, _p, _src, bounds, j):
            return (bounds[j] - 1, bounds[j + 1] - 1)

    assert hls_segments.cut_points(plan, Cuts(), 32) == (311.0, 321.0)
    venc = hls_segments.Plan(**{**plan.__dict__, "venc": 1})
    assert hls_segments.cut_points(venc, Cuts(), 32) == (312.0, 322.0)


# --- end to end, with a real ffmpeg ----------------------------------------------------


def _packets(path: Path, sel: str) -> list[float]:
    rows = subprocess.run(["ffprobe", "-v", "error", "-select_streams", sel, "-show_entries",
                           "packet=pts_time", "-of", "csv=p=0", str(path)],
                          capture_output=True, text=True, check=True)
    return sorted(round(float(x.strip(",")), 6) for x in rows.stdout.split())


@pytest.mark.skipif(shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
                    reason="needs ffmpeg and ffprobe")
def test_the_segments_join_into_the_film_with_seamless_audio(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    film = media / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc=size=160x90:rate=25", "-f", "lavfi",
                    "-i", "sine=frequency=440:sample_rate=48000", "-t", "30",
                    "-c:v", "libx264", "-g", "50", "-c:a", "ac3", "-shortest",
                    str(film)], check=True, timeout=PATIENCE)
    settings = Settings.from_env({"QC_MEDIA_ROOTS": str(media), "QC_CLIPS_DIR": str(tmp_path),
                                  "QC_STATE_DIR": str(tmp_path / "state")})
    with TestClient(create_app(settings)) as c:
        _join(c, film, tmp_path)


def _join(c: TestClient, film: Path, tmp_path: Path) -> None:
    text = c.get("/api/media/hls", params={"path": str(film), "start": 13}).text
    assert "#EXT-X-START:TIME-OFFSET=12.000" in text     # a keyframe every 2 s
    uris = _uris(text)
    assert len(uris) == 4                                # 0-2, 2-12, 12-22, 22-30
    out = tmp_path / "all.mp4"
    with out.open("wb") as fh:
        fh.write(c.get(uris[0].rsplit("/", 1)[0] + "/init.mp4").content)
        for j in (2, 0, 1, 3):                           # the line's first, as a player
            r = c.get(uris[j])
            assert r.status_code == 200
            (tmp_path / f"{j}.m4s").write_bytes(r.content)
        for j in range(4):
            fh.write((tmp_path / f"{j}.m4s").read_bytes())
    off = hls_segments.TS_OFFSET
    video = _packets(out, "v:0")
    assert len(video) == len(set(video)) == 750          # every frame once
    assert video[0] == off and video[-1] == pytest.approx(off + 29.96)
    audio = _packets(out, "a:0")
    steps = [b - a for a, b in zip(audio, audio[1:])]
    assert all(abs(d - 1024 / 48000) < 2e-6 for d in steps)  # no gap, no overlap at a join
    assert audio[0] == off and audio[-1] > off + 29.9
