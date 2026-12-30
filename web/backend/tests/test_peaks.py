"""GET /api/items/peaks and /api/items/snap on ffmpeg-generated fixtures (M18)."""

from __future__ import annotations

import base64
import shutil
import subprocess
import zipfile
from array import array
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quipclipper import waveform
from quipclipper.clip import ClipRange, cut_clip
from quipclipper_web import epub_items, peaks
from quipclipper_web.app import create_app
from quipclipper_web.config import Settings
from waits import wait_until

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def _ff(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


@pytest.fixture(scope="module")
def media(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("media")
    # 1 kHz at 48 kHz, 3 s: a sign change every 0.5 ms.
    _ff("-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=3",
        str(root / "sine.wav"))
    # Tone 0-1 s, silence 1-1.5 s, tone 1.5-2.5 s.
    _ff("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1",
        "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=0.5",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=1",
        "-filter_complex", "[0][1][2]concat=n=3:v=0:a=1", str(root / "gap.wav"))
    # 130 s, long enough that the whole file comes from the overview.
    _ff("-f", "lavfi", "-i", "sine=frequency=200:sample_rate=8000:duration=130",
        str(root / "long.wav"))
    # Video with a keyframe every second (25 fps, GOP 25) and a tone.
    _ff("-f", "lavfi", "-i", "testsrc=size=64x48:rate=25:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=4",
        "-c:v", "mpeg4", "-g", "25", "-c:a", "aac", "-shortest", str(root / "video.mp4"))
    _ff("-f", "lavfi", "-i", "testsrc=size=64x48:rate=25:duration=1", "-an",
        "-c:v", "mpeg4", str(root / "silent-video.mp4"))
    return root


@pytest.fixture
def client(media, tmp_path):
    clips = tmp_path / "clips"
    clips.mkdir()
    app = create_app(Settings.from_env({
        "QC_MEDIA_ROOTS": str(media), "QC_CLIPS_DIR": str(clips),
        "QC_STATE_DIR": str(tmp_path / "state"),
    }))
    with TestClient(app) as c:
        yield c


def _ints(b64: str) -> array:
    a = array("h")
    a.frombytes(base64.b64decode(b64))
    return a


def test_peaks_short_file_is_a_detail_decode(client, media):
    r = client.get("/api/items/peaks", params={"path": str(media / "sine.wav"), "bins": 100})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "peaks" and body["source"] == "detail"
    assert body["bins"] == 100 and body["end"] == pytest.approx(3.0, abs=0.01)
    pairs = _ints(body["data"])
    assert len(pairs) == 200
    # ffmpeg's sine is 1/8 full scale.
    assert max(pairs[1::2]) == pytest.approx(4096, abs=30)
    assert min(pairs[0::2]) == pytest.approx(-4096, abs=30)
    assert body["peak"] == pytest.approx(4096, abs=30)
    assert body["rate"] == 48000


def test_peaks_zoomed_to_samples(client, media):
    r = client.get("/api/items/peaks", params={
        "path": str(media / "sine.wav"), "start": 1.0, "end": 1.001, "bins": 100})
    body = r.json()
    assert body["kind"] == "samples" and body["rate"] == 48000
    assert body["t0"] == 1.0 and body["count"] == 48
    s = _ints(body["data"])
    assert len(s) == 48
    # Two full cycles in 1 ms; a whole number of cycles in, so it starts at zero.
    assert abs(s[0]) < 50 and abs(s[24]) < 50


def test_detail_windows_start_on_the_sample_grid(client, media):
    """A window asked for between two samples starts on the nearer one, and says so, so
    the display, the snap and the cut agree on which sample is where."""
    r = client.get("/api/items/peaks", params={
        "path": str(media / "sine.wav"), "start": 1.0 + 0.3 / 48000, "end": 1.001, "bins": 100})
    assert r.json()["t0"] == 1.0
    full = waveform.decode(media / "sine.wav", start=1.0, duration=0.001)
    assert list(_ints(r.json()["data"])[:20]) == list(full[:20])


def test_peaks_long_file_builds_the_overview_then_serves_it(client, media):
    path = str(media / "long.wav")
    r = client.get("/api/items/peaks", params={"path": path, "bins": 500})
    assert r.status_code in (200, 202)

    def built():
        nonlocal r
        if r.status_code != 202:
            return True
        assert r.json()["kind"] == "pending"
        assert r.json()["overview"]["state"] in ("queued", "building", "ready")
        r = client.get("/api/items/peaks", params={"path": path, "bins": 500})

    wait_until(built, "the overview")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "overview" and body["overview"]["state"] == "ready"
    assert body["rate"] == peaks.OVERVIEW_RATE
    pairs = _ints(body["data"])
    assert len(pairs) == 1000
    assert max(pairs[1::2]) == pytest.approx(4096, abs=60)
    # Short windows still decode in detail once the overview exists.
    r = client.get("/api/items/peaks", params={"path": path, "start": 10, "end": 10.01,
                                               "bins": 400})
    assert r.json()["source"] == "detail" and r.json()["kind"] == "samples"


def test_peaks_cache_file_lands_in_the_state_dir(client, media, tmp_path):
    path = str(media / "long.wav")
    wait_until(lambda: client.get("/api/items/peaks", params={"path": path}).status_code == 200,
               "the overview")
    files = list((tmp_path / "state" / "peaks").glob("*.qcpk"))
    assert len(files) == 1
    assert 0 < files[0].stat().st_size < 30_000  # 130 s at 20 ms buckets, 4 bytes each


def test_peaks_keyframes_for_video(client, media):
    r = client.get("/api/items/peaks", params={
        "path": str(media / "video.mp4"), "start": 0, "end": 3.5, "bins": 50,
        "keyframes": True})
    body = r.json()
    assert r.status_code == 200, r.text
    assert body["keyframes"][:4] == pytest.approx([0.0, 1.0, 2.0, 3.0], abs=0.05)


def test_peaks_errors(client, media, tmp_path):
    outside = tmp_path / "outside.wav"
    shutil.copy(media / "sine.wav", outside)
    assert client.get("/api/items/peaks", params={"path": str(outside)}).status_code == 403
    assert client.get("/api/items/peaks",
                      params={"path": str(media / "nope.wav")}).status_code == 404
    r = client.get("/api/items/peaks", params={"path": str(media / "silent-video.mp4")})
    assert r.status_code == 422
    r = client.get("/api/items/peaks", params={"path": str(media / "sine.wav"),
                                               "start": 2, "end": 1})
    assert r.status_code == 422
    r = client.get("/api/items/peaks", params={"path": str(media / "sine.wav"),
                                               "bins": 100000})
    assert r.status_code == 422
    assert client.get("/api/items/snap", params={"path": str(outside), "t": 1}).status_code == 403
    assert client.get("/api/items/snap", params={"path": str(media / "sine.wav"), "t": 1,
                                                 "mode": "loud"}).status_code == 422
    assert client.get("/api/items/peaks", params={"path": "yt:nosuchvid01"}).status_code == 404


def test_snap_zero_lands_on_a_crossing(client, media):
    r = client.get("/api/items/snap", params={"path": str(media / "sine.wav"), "t": 1.01023})
    body = r.json()
    assert r.status_code == 200 and body["found"]
    # Crossings every 0.5 ms (24 samples): the nearest to 1.01023 is 1.0100.
    assert body["snapped"] == pytest.approx(1.0100, abs=1.5 / 48000)
    assert abs(body["value"]) < 300
    assert body["delta"] == pytest.approx(body["snapped"] - 1.01023, abs=1e-6)


def test_snap_silence_finds_the_gap(client, media):
    r = client.get("/api/items/snap", params={
        "path": str(media / "gap.wav"), "t": 0.8, "mode": "silence", "radius": 1.0})
    body = r.json()
    assert body["found"] and 1.0 <= body["snapped"] <= 1.5
    assert body["level_db"] is None or body["level_db"] < -45
    r = client.get("/api/items/snap", params={
        "path": str(media / "gap.wav"), "t": 0.3, "mode": "silence", "radius": 0.2})
    assert r.json()["found"] is False  # all tone within 0.1-0.5 s


def test_exact_cut_starts_on_the_snapped_crossing(client, media, tmp_path):
    """The cut and the waveform use the same seek, so a clip started at a snapped
    zero crossing begins on that crossing, to the sample."""
    src = media / "video.mp4"
    snap = client.get("/api/items/snap", params={"path": str(src), "t": 1.23456}).json()
    assert snap["found"]
    t = snap["snapped"]
    out = cut_clip(src, ClipRange(t, t + 0.5), kind="audio", lossless=False,
                   audio_codec="wav", out=tmp_path / "c.wav")
    clip = waveform.decode(out)
    ref = waveform.decode(src, start=t, duration=0.5, rate=48000)
    assert abs(clip[0]) <= abs(snap["value"]) + 2
    assert list(clip[:64]) == pytest.approx(list(ref[:64]), abs=2)


def test_exact_cut_matches_the_snap_on_dts_in_matroska(client, media, tmp_path):
    """DTS in Matroska carries timestamps too coarse for -ss to land on the same sample
    twice; the anchored decode still makes the snap and the cut agree to the sample."""
    src = media / "dts.mkv"
    if not src.exists():
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            "sine=frequency=330:sample_rate=48000:duration=14",
                            "-ac", "2", "-c:a", "dca", "-strict", "-2", str(src)])
        if r.returncode != 0:
            pytest.skip("this ffmpeg can't encode DTS")
    for t in (3.21234, 9.996, 12.71877):
        snap = client.get("/api/items/snap", params={"path": str(src), "t": t}).json()
        assert snap["found"], snap
        s = snap["snapped"]
        out = cut_clip(src, ClipRange(s, s + 0.2), kind="audio", lossless=False,
                       audio_codec="wav", out=tmp_path / f"c{t}.wav")
        clip = waveform.decode(out)
        assert abs(clip[0] - snap["value"]) <= 2, (t, list(clip[:4]), snap)


def _hirate_click(path: Path, rate: int) -> float:
    """60 s of silence at ``rate`` with a 2 ms click (1 ms up, 1 ms down, 1/4 scale) at
    33.25 s plus 7 samples. Returns the click's time."""
    if not path.exists():
        n0, half = round(33.25 * rate) + 7, rate // 1000
        _ff("-filter_complex",
            f"anullsrc=r={rate}:cl=mono,atrim=end_sample={n0}[a];"
            f"aevalsrc=exprs='0.25*(1-2*gte(n\\,{half}))':s={rate}:d=0.01,"
            f"atrim=end_sample={2 * half}[c];"
            f"anullsrc=r={rate}:cl=mono:d=26[b];[a][c][b]concat=n=3:v=0:a=1",
            "-c:a", "flac", str(path))
    return (round(33.25 * rate) + 7) / rate


@pytest.mark.parametrize("src_rate", [96000, 88200])
def test_detail_windows_and_snaps_of_a_hirate_file_land_on_the_click(client, media, src_rate):
    """A 96 kHz file draws at 48 kHz (16 kHz past 15 s): every zoom and offset puts the
    click in the right place, to the sample, and a snap finds its middle crossing. Before
    the fix the resampled decode started seconds late (M20)."""
    src = media / f"click{src_rate}.flac"
    click = _hirate_click(src, src_rate)
    for span, before in ((0.008, 0.0031), (2.0, 0.9), (2.0, 1.95), (30.0, 3.7), (30.0, 12.0)):
        start = click - before
        body = client.get("/api/items/peaks", params={
            "path": str(src), "start": start, "end": start + span, "bins": 980}).json()
        assert body["source"] == "detail", body
        rate, data = body["rate"], _ints(body["data"])
        assert rate == (48000 if span <= peaks.DETAIL_FULL_RATE_MAX else 16000)
        if body["kind"] == "samples":
            i = next(k for k, v in enumerate(data) if abs(v) >= 4096)
            assert abs(body["t0"] + i / rate - click) <= 1 / rate, (span, before)
        else:
            w = (body["end"] - start) / body["bins"]  # end stops at the file's end
            b = next(k for k in range(body["bins"]) if data[2 * k + 1] >= 4096)
            assert start + b * w - 1 / rate <= click < start + (b + 1) * w + 1 / rate, \
                (span, before, b)
    snap = client.get("/api/items/snap", params={
        "path": str(src), "t": click + 0.0013, "radius": 0.0005}).json()
    assert snap["found"] and snap["rate"] == 48000, snap
    assert snap["snapped"] == pytest.approx(click + 0.001, abs=1 / 48000)


def test_epub_stored_member_reads_in_place(tmp_path, media):
    epub = tmp_path / "book.epub"
    with zipfile.ZipFile(epub, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.write(media / "sine.wav", "audio/part1.wav", compress_type=zipfile.ZIP_STORED)

    class Seg:
        audio = "audio/part1.wav"

    import quipclipper_web.epub_items as ei
    orig_segment, orig_book = ei._segment, ei.book_for
    ei._segment = lambda book, index: Seg()
    ei.book_for = lambda p: None
    try:
        inp, cleanup = epub_items.segment_audio_input(epub, 0)
    finally:
        ei._segment, ei.book_for = orig_segment, orig_book
    assert inp.startswith("subfile,") and cleanup is None
    s = waveform.decode(inp, start=1.0, duration=0.01)
    assert len(s) == 480 and max(s) == pytest.approx(4096, abs=30)


# --- overview builds: review fixes (M18 review) ---------------------------------------


def _wait_state(store, key, want):
    st = {}

    def there():
        nonlocal st
        st = store.status(key)
        return st["state"] in want

    wait_until(there, lambda: f"one of {want}: {st}")
    return st


def _fake_src(tmp_path, name="a.wav", duration=None):
    f = tmp_path / name
    f.write_bytes(b"x")
    return peaks.AudioSource(input=str(f), basis=f"{f}|{name}", duration=duration)


def test_overview_build_survives_a_flood_on_stderr(tmp_path, monkeypatch):
    """A damaged file makes ffmpeg print more than a pipe holds; the build must not
    deadlock on it (it read stderr only after stdout closed)."""
    flood = ["sh", "-c", "head -c 300000 /dev/zero | tr '\\0' x >&2; head -c 32000 /dev/zero"]
    monkeypatch.setattr(peaks.waveform, "decode_args", lambda *a, **k: flood)
    store = peaks.PeakStore(tmp_path / "state")
    src = _fake_src(tmp_path)
    store.ensure(src)
    assert _wait_state(store, src.key, {"ready", "error"})["state"] == "ready"
    store.shutdown()


def test_overview_build_that_stalls_is_killed(tmp_path, monkeypatch):
    monkeypatch.setattr(peaks, "OVERVIEW_STALL", 0.2)
    monkeypatch.setattr(peaks.waveform, "decode_args", lambda *a, **k: ["sleep", "3600"])
    store = peaks.PeakStore(tmp_path / "state")
    src = _fake_src(tmp_path)
    store.ensure(src)
    st = _wait_state(store, src.key, {"ready", "error"})
    assert st["state"] == "error" and "no audio" in st["error"]
    store.shutdown()


def test_overview_that_cannot_be_saved_is_an_error_not_stuck_building(tmp_path, monkeypatch):
    monkeypatch.setattr(peaks.waveform, "decode_args",
                        lambda *a, **k: ["sh", "-c", "head -c 32000 /dev/zero"])
    state = tmp_path / "state"
    state.mkdir()
    (state / "peaks").write_text("not a folder")
    store = peaks.PeakStore(state)
    src = _fake_src(tmp_path)
    store.ensure(src)
    assert _wait_state(store, src.key, {"ready", "error"})["state"] == "error"
    store.shutdown()


def test_overview_queue_serves_the_newest_and_drops_the_oldest(tmp_path, monkeypatch):
    gate = tmp_path / "gate"
    monkeypatch.setattr(
        peaks.waveform, "decode_args",
        lambda *a, **k: ["sh", "-c", f"while [ ! -e {gate} ]; do sleep 0.05; done; "
                                     "head -c 3200 /dev/zero"])
    store = peaks.PeakStore(tmp_path / "state")
    srcs = [_fake_src(tmp_path, f"{i}.wav") for i in range(6)]
    store.ensure(srcs[0])
    _wait_state(store, srcs[0].key, {"building"})  # held by the gate from here on
    for s in srcs[1:]:
        store.ensure(s)
    # 0 runs; 1 and 2 were dropped (only MAX_QUEUED wait); 5 is next.
    assert store.status(srcs[0].key)["state"] == "building"
    assert store.status(srcs[1].key)["state"] == "none"
    gate.touch()
    assert _wait_state(store, srcs[5].key, {"ready"})["state"] == "ready"
    assert _wait_state(store, srcs[3].key, {"ready"})["state"] == "ready"
    store.shutdown()


def test_detail_peaks_put_short_audio_where_it_is(client, tmp_path, media):
    """10 s of video with 6 s of audio: a 4-10 s window draws the audio in 4-6 s and
    leaves 6-10 s flat, instead of stretching 2 s of samples over 6 s."""
    src = media / "short-audio.mp4"
    if not src.exists():
        _ff("-f", "lavfi", "-i", "testsrc=size=64x48:rate=25:duration=10",
            "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000:duration=6",
            "-c:v", "mpeg4", "-c:a", "aac", str(src))
    r = client.get("/api/items/peaks", params={"path": str(src), "start": 4, "end": 10,
                                               "bins": 60})
    assert r.status_code == 200, r.text
    pairs = _ints(r.json()["data"])
    maxima = pairs[1::2]
    assert min(maxima[:18]) > 1000      # 4.0-5.8 s: tone
    assert max(maxima[22:]) == 0        # 6.2-10 s: no audio


# --- the Channels picker (M18): the waveform draws the picked channel -----------------


@pytest.fixture(scope="module")
def stereo(tmp_path_factory) -> Path:
    """A media root with one stereo file: a tone on the left, silence on the right."""
    root = tmp_path_factory.mktemp("stereo")
    _ff("-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000:duration=3",
        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=3", "-filter_complex",
        "[0][1]join=inputs=2:channel_layout=stereo", str(root / "lr.wav"))
    return root


@pytest.fixture
def stereo_client(stereo, tmp_path):
    clips = tmp_path / "clips"
    clips.mkdir()
    app = create_app(Settings.from_env({
        "QC_MEDIA_ROOTS": str(stereo), "QC_CLIPS_DIR": str(clips),
        "QC_STATE_DIR": str(tmp_path / "state"),
    }))
    with TestClient(app) as c:
        yield c


def test_peaks_follow_the_channel(stereo_client, stereo):
    path = str(stereo / "lr.wav")

    def top(chan):
        params = {"path": path, "bins": 100}  # 30 ms a bin: always a detail decode
        if chan:
            params["chan"] = chan
        r = stereo_client.get("/api/items/peaks", params=params)
        assert r.status_code == 200, r.text
        assert r.json()["source"] == "detail"
        return max(_ints(r.json()["data"])[1::2])

    left, right, both = top("FL"), top("FR"), top(None)
    assert left == pytest.approx(4096, abs=30)
    assert right == 0
    # Every channel mixed to mono: the tone at half the level.
    assert 0 < both < left
    assert top("whole") == both
    assert top("front") == both  # the pair is the whole stereo stream


def test_snap_follows_the_channel(stereo_client, stereo):
    path = str(stereo / "lr.wav")
    r = stereo_client.get("/api/items/snap", params={
        "path": path, "t": 1.0, "mode": "silence", "radius": 0.5, "chan": "FR"})
    assert r.status_code == 200 and r.json()["found"]  # the right channel is all silence
    r = stereo_client.get("/api/items/snap", params={
        "path": path, "t": 1.0, "mode": "silence", "radius": 0.5, "chan": "FL"})
    assert r.json()["found"] is False


def test_a_channel_the_stream_lacks_is_400(stereo_client, stereo):
    path = str(stereo / "lr.wav")
    for chan in ("FC", "back", "nonsense"):
        r = stereo_client.get("/api/items/peaks", params={"path": path, "chan": chan})
        assert r.status_code == 400, (chan, r.text)
        assert "no channel or group" in r.json()["detail"]
    r = stereo_client.get("/api/items/snap", params={"path": path, "t": 1, "chan": "LFE"})
    assert r.status_code == 400


def test_each_channel_has_its_own_overview_key(tmp_path):
    whole = peaks.AudioSource(input="a.wav", basis="b", audio=0)
    left = peaks.AudioSource(input="a.wav", basis="b", audio=0, channels=("FL",))
    front = peaks.AudioSource(input="a.wav", basis="b", audio=0, channels=("FL", "FR"))
    assert len({whole.key, left.key, front.key}) == 3
    # Whole-file overviews built before channels existed keep their cache key.
    import hashlib
    assert whole.key == hashlib.sha1(b"b|a:0").hexdigest()[:24]


def _peak_threads() -> set:
    import threading

    return {t for t in threading.enumerate() if t.name == "qc-peaks"}


def test_the_overview_worker_starts_with_the_first_build_not_with_the_app(tmp_path):
    """An app that never draws a waveform owns no worker thread, so apps dropped without
    a shutdown (as most tests do) don't each leave one behind: hundreds of idle threads
    made the peaks tests' fork fail with ENOMEM on a CI runner."""
    before = _peak_threads()
    for i in range(3):
        create_app(Settings.from_env({
            "QC_MEDIA_ROOTS": str(tmp_path), "QC_CLIPS_DIR": str(tmp_path / f"c{i}"),
            "QC_STATE_DIR": str(tmp_path / f"s{i}"),
        }))
    assert _peak_threads() <= before  # an earlier test's may end meanwhile
    store = peaks.PeakStore(tmp_path / "state")
    assert store._worker is None
    store.shutdown()
    # Shut down before any build: nothing starts afterwards either.
    assert store.ensure(_fake_src(tmp_path, "a.wav"))["state"] == "none"
    assert store._worker is None
