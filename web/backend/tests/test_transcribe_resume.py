"""Transcriptions carry on after a server restart (M21): the requests on record, and what
the next start does with them. No whisper is run: a stand-in hears each 5 s chunk, and holds at
a chunk of the test's choosing until the job is stopped."""

from __future__ import annotations

import contextlib
import json
import threading
from pathlib import Path

import pytest

import test_transcribe_api as api
from quipclipper import transcribe as stt
from quipclipper.models import Cue
from quipclipper_web import stt_requests

env = api.env
_client, _wait = api._client, api._wait
PATIENCE = 120  # seconds before a wait on a condition gives up; nothing takes that long


@contextlib.contextmanager
def _server(env):
    """A server from its start to its shutdown, and until its workers have ended too: a
    real one's process waits for them, so the next never overlaps it."""
    import quipclipper_web.app as web

    pools = []

    class Registry(web.JobRegistry):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            pools.append(self._pool)

    with pytest.MonkeyPatch.context() as m:
        m.setattr(web, "JobRegistry", Registry)
        client = _client(env)
    with client as c:
        yield c
    for pool in pools:
        pool.shutdown(wait=True)


class Ears:
    """The stand-in for whisper: the chunks it was given, and where it holds or breaks."""

    def __init__(self) -> None:
        self.heard: list[tuple[str, float, float]] = []
        self.hold: float | None = None  # the chunk start to stop at
        self.fail: Exception | None = None
        self.holding = threading.Event()

    def __call__(self, media, s, e, *, cancelled, model, **_):
        if self.fail is not None:
            raise self.fail
        if self.hold == s:
            self.holding.set()
            stopped = threading.Event()  # never set: only a pause between looks
            while not cancelled():
                stopped.wait(0.01)
            raise stt.Cancelled()
        self.heard.append((Path(media).name, s, e))
        return [Cue(1, s + 1, s + 2, f"line at {s:g}", source="machine")]

    def spans(self) -> list[tuple[float, float]]:
        return [(s, e) for _, s, e in self.heard]


@pytest.fixture
def ears(monkeypatch):
    import quipclipper_web.app as web

    fake = Ears()
    monkeypatch.setattr(stt, "transcribe_range", fake)
    monkeypatch.setattr(stt, "chunks", lambda s, e, size=None: [
        (a, min(a + 5.0, e)) for a in [s + 5.0 * i for i in range(int((e - s + 4.99) // 5))]])
    monkeypatch.setattr(stt.waveform, "native_rate", lambda *a: 48000)
    monkeypatch.setattr(web.media, "probe_duration", lambda p: 20.0)
    return fake


@pytest.fixture
def talk(env) -> Path:
    """A 20 s file with subtitles, so nothing probes it; ``file`` hears all of it."""
    return _media(env, "talk.mkv")


def _media(env, name: str) -> Path:
    p = Path(env["QC_MEDIA_ROOTS"]) / name
    p.parent.mkdir(exist_ok=True)
    p.write_bytes(b"x")
    p.with_suffix(".en.srt").write_text(api.SRT)
    return p


def _file(env) -> Path:
    return Path(env["QC_STATE_DIR"]) / stt_requests.FILE_NAME


def _on_record(env) -> list[dict]:
    try:
        return json.loads(_file(env).read_text())["requests"]
    except FileNotFoundError:
        return []


def _write(env, *requests) -> None:
    _file(env).parent.mkdir(exist_ok=True)
    _file(env).write_text(json.dumps({"version": stt_requests.VERSION, "requests": requests}))


def _entry(path, *, crashes=0, **request) -> dict:
    return {"key": f"k:{path}", "kind": "item", "redone": [], "crashes": crashes,
            "request": {"path": str(path), "mode": "file", "model": "small.en", **request}}


def _start(c, path, **body) -> str:
    r = c.post("/api/items/transcribe", json={"path": str(path), "mode": "file", **body})
    assert r.status_code == 200, r.text
    return r.json()["job_id"]


def _jobs(c) -> list[dict]:
    """The jobs, oldest first, once the start has queued what was on record."""
    c.app.state.stt_resume.join(PATIENCE)
    assert not c.app.state.stt_resume.is_alive()
    return sorted(c.get("/api/jobs").json()["jobs"], key=lambda j: j["created"])


def _settled(env, n: int) -> list[dict]:
    """The record once it holds ``n`` requests (the worker settles it after the status)."""
    pause = threading.Event()
    for _ in range(100 * PATIENCE):
        if len(_on_record(env)) == n:
            break
        pause.wait(0.01)
    got = _on_record(env)
    assert len(got) == n, got
    return got


def test_a_request_is_on_record_until_its_job_is_done(env, ears, talk):
    ears.hold = 0.0
    c = _client(env)
    assert _on_record(env) == []
    job = _start(c, talk, audio=1)
    assert ears.holding.wait(PATIENCE)
    (rec,) = _on_record(env)
    assert rec["kind"] == "item" and rec["request"] == {
        "path": str(talk), "mode": "file", "start": None, "end": None, "model": "small.en",
        "audio": 1, "redo": False}
    # One waiting behind it is on record too, in its order; done, each comes off.
    other = _start(c, _media(env, "b.mkv"))
    assert [Path(r["request"]["path"]).name for r in _on_record(env)] == ["talk.mkv", "b.mkv"]
    ears.hold = None
    c.delete(f"/api/jobs/{job}")
    assert _wait(c, other)["status"] == "done"
    _settled(env, 0)


def test_a_failed_one_comes_off_the_record(env, ears, talk):
    ears.fail = RuntimeError("whisper-cli failed (1): no")
    c = _client(env)
    assert _wait(c, _start(c, talk))["status"] == "failed"
    _settled(env, 0)


def test_a_cancelled_one_does_not_come_back(env, ears, talk):
    ears.hold = 5.0
    with _server(env) as c:
        running = _start(c, talk)
        queued = _start(c, _media(env, "b.mkv"))
        assert ears.holding.wait(PATIENCE)
        assert c.delete(f"/api/jobs/{queued}").json() == {"cancelled": queued}
        assert c.delete(f"/api/jobs/{running}").json() == {"cancelling": running}
        assert _on_record(env) == []  # at once, whatever the server does next
    with _server(env) as c:
        assert _jobs(c) == []


def test_a_restart_carries_on_from_the_finished_chunks(env, ears, talk):
    ears.hold = 10.0
    with _server(env) as c:
        _start(c, talk)
        _start(c, _media(env, "b.mkv"))
        assert ears.holding.wait(PATIENCE)
    # The shutdown stopped the one and dropped the other: neither was a person's doing.
    assert _wait(c, c.get("/api/jobs").json()["jobs"][-1]["id"])["status"] == "cancelled"
    assert [Path(r["request"]["path"]).name for r in _on_record(env)] == ["talk.mkv", "b.mkv"]
    assert ears.spans() == [(0.0, 5.0), (5.0, 10.0)]

    ears.hold, ears.heard = None, []
    with _server(env) as c:
        first, second = _jobs(c)
        assert first["label"] == ("Transcribe the whole file of talk.mkv (small.en), "
                                  "carried on after a restart")
        done = _wait(c, first["id"])
        assert done["status"] == "done" and done["result"]["transcribed"] == [[10.0, 20.0]]
        assert _wait(c, second["id"])["status"] == "done"
        assert ears.heard[:2] == [("talk.mkv", 10.0, 15.0), ("talk.mkv", 15.0, 20.0)]
        lines = c.get("/api/items/transcript", params={"path": str(talk)}).json()["lines"]
        assert [x["text"] for x in lines] == [f"line at {s}" for s in (0, 5, 10, 15)]
        _settled(env, 0)
    with _server(env) as c:
        assert _jobs(c) == []


def test_the_items_page_finds_the_carried_on_job(env, ears, talk):
    _write(env, _entry(talk))
    ears.hold = 0.0
    with _server(env) as c:
        (job,) = _jobs(c)
        info = c.get("/api/items/transcript", params={"path": str(talk)}).json()
        assert info["job"] == job["id"]
        # The same request from a person joins it instead of queueing a twin.
        r = c.post("/api/items/transcribe", json={"path": str(talk), "mode": "file"}).json()
        assert r == {"job_id": job["id"], "existing": True}
        assert len(_on_record(env)) == 1


def test_a_redo_carries_on_instead_of_starting_over(env, ears, talk):
    # Everything is transcribed already; then someone asks for it again, as Transcribe
    # selection does. What the redo itself has heard is all it may skip.
    with _server(env) as c:
        _wait(c, _start(c, talk))
    ears.hold, ears.heard = 10.0, []
    body = {"mode": "range", "start": 0, "end": 20, "redo": True}
    with _server(env) as c:
        _start(c, talk, **body)
        assert ears.holding.wait(PATIENCE)
    assert ears.spans() == [(0.0, 5.0), (5.0, 10.0)]
    (rec,) = _on_record(env)
    assert rec["redone"] == [[0.0, 10.0]]

    # Stopped twice: the second stop adds to what the first had heard.
    ears.hold, ears.heard = 15.0, []
    ears.holding.clear()
    with _server(env) as c:
        assert ears.holding.wait(PATIENCE)
    assert ears.spans() == [(10.0, 15.0)] and _on_record(env)[0]["redone"] == [[0.0, 15.0]]
    ears.hold, ears.heard = None, []
    with _server(env) as c:
        assert _wait(c, _jobs(c)[0]["id"])["status"] == "done"
        assert ears.spans() == [(15.0, 20.0)]
        _settled(env, 0)
        # The next redo is a new request: all of it again.
        ears.heard = []
        _wait(c, _start(c, talk, **body))
        assert len(ears.heard) == 4


def test_a_redo_of_a_file_replaced_since_hears_all_of_it(env, ears, talk):
    rec = _entry(talk, mode="range", start=0, end=20, redo=True)
    _write(env, {**rec, "redone": [[0.0, 10.0]]})  # and no transcript of this file has it
    with _server(env) as c:
        assert _wait(c, _jobs(c)[0]["id"])["status"] == "done"
    assert ears.spans() == [(0.0, 5.0), (5.0, 10.0), (10.0, 15.0), (15.0, 20.0)]


def test_a_folder_run_carries_on(env, ears):
    root = Path(env["QC_MEDIA_ROOTS"])
    for name in ("a.mkv", "b.mkv"):
        _media(env, f"show/{name}")
    ears.hold = 6.5  # the gap runs from 1.5 s, so this is the second chunk
    with _server(env) as c:
        c.post("/api/search/folder/transcribe", json={"path": str(root / "show"), "mode": "gaps"})
        assert ears.holding.wait(PATIENCE)
    (rec,) = _on_record(env)
    assert rec["kind"] == "folder" and rec["request"]["path"] == str(root / "show")
    ears.hold, ears.heard = None, []
    with _server(env) as c:
        (job,) = _jobs(c)
        assert job["label"].endswith("in show (small.en), carried on after a restart")
        assert _wait(c, job["id"])["status"] == "done"
        assert ears.heard[0] == ("a.mkv", 6.5, 11.5)
        assert [n for n, s, _ in ears.heard if s == 1.5] == ["b.mkv"]
        _settled(env, 0)


def test_bad_and_stale_records_are_dropped_and_the_rest_carry_on(env, ears, talk, caplog):
    root = Path(env["QC_MEDIA_ROOTS"])
    _write(env, "nonsense", {"kind": "item"}, {"key": "k", "kind": "other", "request": {}},
           {**_entry(talk), "key": "p", "request": {}},
           {**_entry(talk), "key": "m", "request": {"path": str(talk), "mode": "sideways"}},
           _entry(root / "gone.mkv"), _entry("/etc/passwd"),
           _entry(root / "x.mkv", crashes=stt_requests.MAX_CRASHES),
           {**_entry(talk, model="medium.en"), "key": "no such model"},
           _entry(talk))
    with _server(env) as c:
        (job,) = _jobs(c)
        assert "talk.mkv (small.en)" in job["label"]
        assert _wait(c, job["id"])["status"] == "done"
        _settled(env, 0)
    said = caplog.text
    assert "gone.mkv" in said and "medium.en" in said and "died 3 times" in said


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"version": 99, "requests": []}',
                                  '{"version": 1, "requests": 5}'])
def test_a_broken_record_file_never_stops_the_start(env, ears, talk, text):
    _file(env).parent.mkdir()
    _file(env).write_text(text)
    with _server(env) as c:
        assert _jobs(c) == []
        assert _wait(c, _start(c, talk))["status"] == "done"
        _settled(env, 0)


def test_records_wait_while_transcription_is_off_or_not_set_up(env, ears, talk):
    _write(env, _entry(talk))
    bare = {k: v for k, v in env.items() if not k.startswith("QC_WHISPER")}
    for more in ({"QC_TRANSCRIBE": "0"},
                 {"QC_TRANSCRIBE": "1", "QC_WHISPER_BIN": "/nowhere/whisper-cli"}):
        with _server({**bare, **more}) as c:
            assert _jobs(c) == []
        assert len(_on_record(env)) == 1
    with _server(env) as c:
        assert _wait(c, _jobs(c)[0]["id"])["status"] == "done"


def test_a_record_waits_for_an_unmounted_root(env, ears, talk):
    _write(env, _entry(talk))
    root = Path(env["QC_MEDIA_ROOTS"])
    away = root.rename(root.with_name("away"))
    root.mkdir()  # the empty mount point
    with _server(env) as c:
        assert _jobs(c) == []
    assert len(_on_record(env)) == 1
    root.rmdir()
    away.rename(root)
    with _server(env) as c:
        assert _wait(c, _jobs(c)[0]["id"])["status"] == "done"


def test_deaths_in_a_row_are_counted_and_a_finished_chunk_clears_them(env, ears, talk):
    ears.hold = 0.0
    _write(env, _entry(talk, crashes=1))
    with _server(env) as c:
        assert ears.holding.wait(PATIENCE)
        assert _on_record(env)[0]["crashes"] == 2  # what a kill right now would leave
    assert _on_record(env)[0]["crashes"] == 0  # a shutdown is no death
    ears.hold = 5.0
    ears.holding.clear()
    with _server(env) as c:
        assert ears.holding.wait(PATIENCE)
        assert _on_record(env)[0]["crashes"] == 0


def test_whisper_stopped_along_with_the_server_stays_on_record(env, ears, talk):
    # A service manager signals every process of the service at once: whisper-cli dies, and
    # its job ends, before the server has begun to shut down. That is no failure.
    ears.fail = stt.Terminated("whisper-cli")
    with _server(env) as c:
        job = _wait(c, _start(c, talk))
    assert job["status"] == "failed" and "carries on" in job["error"]
    assert _on_record(env)[0]["crashes"] == 0
    ears.fail = None
    with _server(env) as c:
        assert _wait(c, _jobs(c)[0]["id"])["status"] == "done"
        _settled(env, 0)


def test_dismissing_a_cut_short_job_forgets_it(env, ears, talk):
    ears.fail = stt.Terminated("whisper-cli")
    c = _client(env)
    job = _start(c, talk)
    _wait(c, job)
    c.delete(f"/api/jobs/{job}")
    assert _on_record(env) == []


def test_a_shutdown_settles_the_record_before_the_worker_does(env, ears, talk, monkeypatch):
    # The process can end as soon as the shutdown has: nothing may be left to its workers.
    hearing, go_on = threading.Event(), threading.Event()

    def deaf(*a, cancelled, **k):
        hearing.set()
        go_on.wait(PATIENCE)
        raise stt.Cancelled()

    monkeypatch.setattr(stt, "transcribe_range", deaf)
    with _client(env) as c:
        job = _start(c, talk)
        assert hearing.wait(PATIENCE)
        assert _on_record(env)[0]["crashes"] == 1
    try:
        assert _on_record(env)[0]["crashes"] == 0
    finally:
        go_on.set()
    _wait(c, job)
