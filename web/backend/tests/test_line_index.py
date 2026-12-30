"""The line index (M27): a library-wide line search scores only the cues that could match.

The index must give the same results as scoring every cue (the recall test compares the
endpoint with and without it on a corpus of files, queries typed right and misheard),
be built for a cache that existed before it (backfill, resumable), survive a restart,
and stay right when files are re-indexed or removed. A big folder set's listing is kept
between searches (folder_cache).
"""

from __future__ import annotations

import os
import random
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quipclipper.models import Cue
from quipclipper.search import Prefilter, search
from quipclipper_web import folder_cache
from quipclipper_web import sub_cache as sub_cache_mod
from quipclipper_web.app import create_app
from quipclipper_web.config import Settings
from quipclipper_web.line_index import (
    FILE_NAME, LineIndex, _decode, _decode_place, _encode, _encode_place,
)
from quipclipper_web.sub_cache import SubtitleCache
from waits import PATIENCE, wait_until

LINES = [
    "You're gonna need a bigger boat.", "May the Force be with you.", "I'll be back.",
    "Here's looking at you, kid.", "You can't handle the truth!", "Make it so, Number One.",
    "Houston, we have a problem.", "Winter is coming.", "No, no, no!", "I am your father.",
]
FILLER = ("the a you i to and it of that is what we me my no have your be so just know do "
          "all but like with oh yeah right get boat force back kid truth home father").split()
QUERIES = [
    "you're gonna need a bigger boat", "may the force be with you", "i'll be back",
    "you can't handle the truth", "make it so", "winter is coming", "no no",
    "you're gonna need a bigger goat", "may the horse be with you", "i'll be black",
    "houston we have problem", "here's looking at you kid all", "make it sew",
    "what do you want", "boat", "こんにちは",
]


def _srt(rnd: random.Random, n: int) -> str:
    out = []
    for i in range(n):
        if rnd.random() < 0.15:
            text = rnd.choice(LINES)
        else:
            text = " ".join(rnd.choice(FILLER) for _ in range(rnd.randint(1, 8)))
        s, e = i * 3, i * 3 + 2
        out.append(f"{i + 1}\n00:{s // 60:02d}:{s % 60:02d},000 --> "
                   f"00:{e // 60:02d}:{e % 60:02d},000\n{text}\n")
    return "\n".join(out)


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setattr(sub_cache_mod, "list_embedded_tracks", lambda v: [])
    monkeypatch.setattr("quipclipper.subtitles.list_embedded_tracks", lambda v: [])
    rnd = random.Random(5)
    media = tmp_path / "media"
    for show in ("alpha", "beta"):
        (media / show).mkdir(parents=True)
        for k in range(12):
            (media / show / f"{show}.e{k:02d}.mkv").write_bytes(b"")
            (media / show / f"{show}.e{k:02d}.srt").write_text(_srt(rnd, rnd.randint(5, 80)))
    return media


def _client(tmp_path, media) -> TestClient:
    c = TestClient(create_app(Settings.from_env({
        "QC_MEDIA_ROOTS": str(media), "QC_STATE_DIR": str(tmp_path / "state"),
        "QC_INDEX_CHECK_INTERVAL": "0", "QC_TRANSCRIBE": "off"})))
    c.headers["X-Quipclipper"] = "1"
    return c


def _index_all(c, media):
    for show in ("alpha", "beta"):
        r = c.post("/api/search/folder/index", params={"path": str(media / show)})
        assert r.status_code == 200


def _search(c, media, q, **kw):
    params = {"path": [str(media / "alpha"), str(media / "beta")], "query": q, **kw}
    r = c.get("/api/search/folder", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_recall_same_as_scoring_every_cue(tmp_path, lib, monkeypatch):
    c = _client(tmp_path, lib)
    _index_all(c, lib)
    assert c.get("/api/search/line-index").json()["entries"] == 24
    tunings = [{}, {"min_score": 40, "max_span": 2}, {"min_score": 90, "limit": 20},
               {"min_score": 0, "max_span": 1}]
    narrowed = []
    real = LineIndex.search

    def spy(self, *a, **k):
        got = real(self, *a, **k)
        narrowed.append(got)
        return got

    monkeypatch.setattr(LineIndex, "search", spy)
    with_index = {(q, i): _search(c, lib, q, **t) for q in QUERIES for i, t in enumerate(tunings)}
    assert any(r["count"] for r in with_index.values())
    # The index answered (all but the unspaced query) and left files out.
    assert sum(g is not None for g in narrowed) == (len(QUERIES) - 1) * len(tunings)
    assert any(g is not None and 0 < len(g) < 24 for g in narrowed)
    # The old path: the index can't answer, so every cue is scored.
    monkeypatch.setattr(LineIndex, "search", lambda *a, **k: None)
    for (q, i), got in with_index.items():
        assert got == _search(c, lib, q, **tunings[i]), q


def test_worker_processes_give_the_same_results(tmp_path, lib, monkeypatch):
    """A big library is searched in worker processes, each a range of entries: the
    answers are the ones the server's own process gives."""
    c = _client(tmp_path, lib)
    _index_all(c, lib)
    queries = ["may the force be with you", "no no", "you're gonna need a bigger goat", "boat"]
    here = {q: _search(c, lib, q) for q in queries}
    used = []
    real = LineIndex._get_pool

    def pool(self, workers):
        used.append(self)
        return real(self, workers)

    monkeypatch.setattr(LineIndex, "parallel_min", 1)
    monkeypatch.setattr(LineIndex, "_workers", 3)  # however many cores the host has
    monkeypatch.setattr(LineIndex, "_get_pool", pool)
    try:
        for q in queries:
            assert _search(c, lib, q) == here[q], q
        assert used and used[0]._pool is not None
    finally:
        for idx in used:
            idx.close()


def test_files_not_yet_in_the_index_are_still_searched(tmp_path, lib):
    state = tmp_path / "state"
    # Indexed before the line index existed: the cache has them, the index doesn't.
    plain = SubtitleCache(state)
    for v in sorted(lib.rglob("*.mkv")):
        plain.resolve(v)
    c = _client(tmp_path, lib)
    assert c.get("/api/search/line-index").json()["entries"] == 0
    before = _search(c, lib, "make it so")
    assert before["count"] > 0
    # The backfill fills it in from the cache (no extraction), and the results stay.
    c.app.state  # noqa: B018 - the app is built
    with c:  # runs the lifespan: the backfill thread starts with the server
        wait_until(lambda: c.get("/api/search/line-index").json()["backfill"]["state"]
                   in ("ready", "failed"), "the backfill")
        st = c.get("/api/search/line-index").json()
        assert st["backfill"]["state"] == "ready", st
        assert st["entries"] == 24 and st["backfill"]["added"] == 24
        assert _search(c, lib, "make it so") == before


def test_reindex_and_removal_keep_the_index_right(tmp_path, lib):
    c = _client(tmp_path, lib)
    _index_all(c, lib)
    v = lib / "alpha" / "alpha.e00.mkv"
    srt = v.with_suffix(".srt")
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nThe quokka sings at midnight.\n")
    st = srt.stat()
    os.utime(srt, (st.st_atime, st.st_mtime + 10))
    assert _search(c, lib, "quokka sings at midnight")["count"] == 0  # changed, not indexed
    r = c.post("/api/index/file", json={"paths": [str(v)]})
    assert r.status_code in (200, 202), r.text
    wait_until(lambda: _search(c, lib, "quokka sings at midnight")["count"], "the new line")
    hit = _search(c, lib, "quokka sings at midnight")
    assert [m["path"] for m in hit["matches"]] == [str(v)]
    assert c.get("/api/search/line-index").json()["entries"] == 24  # the old entry went
    # Re-index the folder from scratch: every entry is replaced, none left behind.
    r = c.post("/api/search/folder/index", params={"path": str(lib / "alpha"), "force": True})
    assert r.status_code == 200
    idx = LineIndex(tmp_path / "state" / FILE_NAME)
    names = {p.name for p in (tmp_path / "state" / "sub_cache").glob("*.json")}
    assert idx.names() <= names and len(idx) == 24


def test_index_survives_a_restart_and_rebuilds_a_bad_file(tmp_path):
    path = tmp_path / FILE_NAME
    cues = [Cue(index=1, start=0, end=1, text="Make it so."),
            Cue(index=2, start=1, end=2, text="Engage!")]
    idx = LineIndex(path)
    assert idx.add("a.json", cues, stamp=1)
    pf = Prefilter("make it so", 60.0)
    assert idx.candidates(pf, ["a.json"], 3) == {"a.json": [(0, 1)]}
    again = LineIndex(path)
    assert again.names() == {"a.json"}
    assert again.candidates(pf, ["a.json"], 3) == {"a.json": [(0, 1)]}
    assert again.remove("a.json") and not again.remove("a.json")
    assert LineIndex(path).candidates(pf, ["a.json"], 3) == {}
    # Another schema version: started over.
    again.add("b.json", cues)
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE meta SET value='0' WHERE key='version'")
    assert len(LineIndex(path)) == 0
    # Not a database at all: started over too.
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    path.write_bytes(b"not sqlite" * 100)
    fresh = LineIndex(path)
    assert fresh.usable and len(fresh) == 0


def test_backfill_is_resumable_and_follows_rewrites(tmp_path):
    files = {}
    for k in range(5):
        f = tmp_path / f"{k}.json"
        f.write_text("x")
        files[f] = [Cue(index=1, start=0, end=1, text=f"word{k} make it so")]
    idx = LineIndex(tmp_path / FILE_NAME)
    stop = threading.Event()
    seen = []

    def read(f):
        seen.append(f.name)
        if len(seen) == 2:
            stop.set()
        return files[f]

    st = idx.backfill(lambda: sorted(files), read, stop=stop)
    assert st["state"] == "stopped" and len(idx) == 2
    st = idx.backfill(lambda: sorted(files), read)
    assert st["state"] == "ready" and len(idx) == 5 and st["added"] == 3
    # An entry rewritten since (a new mtime) is indexed again; one gone is dropped.
    f0 = sorted(files)[0]
    files[f0] = [Cue(index=1, start=0, end=1, text="quokka")]
    os.utime(f0, ns=(1, 10**18))
    f1 = sorted(files)[1]
    f1.unlink()
    del files[f1]
    st = idx.backfill(lambda: sorted(files), read)
    assert st["added"] == 1 and st["removed"] == 1 and len(idx) == 4
    assert idx.candidates(Prefilter("quokka", 60), [f0.name], 3) == {f0.name: [(0, 0)]}


def test_positions_round_trip():
    for n, ps in ((10, [0, 9]), (1000, [3, 999]), (1000, list(range(0, 1000, 3))),
                  (70000, [0, 69999])):
        assert _decode(_encode(ps, n)) == sum(1 << p for p in ps)


def test_places_round_trip():
    for n, cs, offs in ((10, [0, 0, 9], [0, 4, 250]), (1000, [3, 999], [300, 0]),
                        (70000, [0, 69999], [1, 2]), (5, [], [])):
        got = _decode_place(_encode_place(cs, offs, n))
        assert (list(got[0]), list(got[1])) == (cs, offs)


def test_an_index_of_the_old_format_is_rebuilt_from_the_cache(tmp_path):
    """Format 1 had no word places: the file is started over, and the backfill run with
    the server fills it in again from the cached subtitles, with its progress."""
    path = tmp_path / FILE_NAME
    with sqlite3.connect(path) as conn:  # a format-1 file, as an older server left it
        conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                           "INSERT INTO meta VALUES ('version', '1');"
                           "CREATE TABLE entry (id INTEGER PRIMARY KEY, name TEXT);"
                           "INSERT INTO entry VALUES (1, 'a.json');")
    idx = LineIndex(path)
    assert idx.usable and len(idx) == 0
    f = tmp_path / "a.json"
    f.write_text("x")
    cue = Cue(index=1, start=0, end=1, text="May the Force be with you.")
    st = idx.backfill(lambda: [f], lambda _: [cue])
    assert st["state"] == "ready" and st["done"] == st["total"] == 1 and len(idx) == 1
    assert idx.candidates(Prefilter("may the force be with you", 60), ["a.json"], 3) == {
        "a.json": [(0, 0)]}


def test_typo_words_come_from_the_whole_vocabulary(tmp_path):
    idx = LineIndex(tmp_path / FILE_NAME)
    idx.add("a.json", [Cue(index=1, start=0, end=1, text="You're gonna need a bigger boat")])
    idx.add("b.json", [Cue(index=1, start=0, end=1, text="Unrelated words entirely here")])
    for q in ("you're gonna need a biger boat", "youre gona need a bigger boats"):
        pf = Prefilter(q, 60.0)
        assert idx.candidates(pf, ["a.json", "b.json"], 3) == {"a.json": [(0, 0)]}
        cues = [Cue(index=1, start=0, end=1, text="You're gonna need a bigger boat")]
        assert search(q, cues)  # and the engine agrees it matches


def test_a_big_folder_listing_is_kept(tmp_path, lib, monkeypatch):
    monkeypatch.setattr(folder_cache, "MIN_FILES", 10)
    monkeypatch.setattr(folder_cache, "REFRESH_AFTER", 3600.0)
    c = _client(tmp_path, lib)
    _index_all(c, lib)
    first = _search(c, lib, "make it so")
    # A file added outside QuipClipper isn't listed until the listing is refreshed...
    new = lib / "alpha" / "alpha.e99.mkv"
    new.write_bytes(b"")
    new.with_suffix(".srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nThe quokka sings at midnight.\n")
    SubtitleCache(tmp_path / "state").resolve(new)
    assert _search(c, lib, "quokka sings")["count"] == 0
    assert _search(c, lib, "make it so") == first
    # ...but a file re-indexed through QuipClipper is searched at once.
    v = lib / "beta" / "beta.e03.mkv"
    srt = v.with_suffix(".srt")
    srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nA platypus plays the oboe.\n")
    st = srt.stat()
    os.utime(srt, (st.st_atime, st.st_mtime + 10))
    c.post("/api/items/subtitles/reindex", params={"path": str(v)})
    hit = _search(c, lib, "platypus plays the oboe")
    assert [m["path"] for m in hit["matches"]] == [str(v)]


def test_the_whole_library_is_listed_when_the_server_starts(tmp_path, lib, monkeypatch):
    """The first whole-library search after a restart finds the listing made already."""
    monkeypatch.setattr(folder_cache, "MIN_FILES", 10)
    monkeypatch.setattr(folder_cache, "REFRESH_AFTER", 3600.0)
    _index_all(_client(tmp_path, lib), lib)
    kept = []
    real = folder_cache.ListingCache.get

    def spy(self, *a, **k):
        got = real(self, *a, **k)
        kept.append(got[1])
        return got

    monkeypatch.setattr(folder_cache.ListingCache, "get", spy)
    app = create_app(Settings.from_env({
        "QC_MEDIA_ROOTS": str(lib), "QC_STATE_DIR": str(tmp_path / "state"),
        "QC_INDEX_CHECK_INTERVAL": "0", "QC_TRANSCRIBE": "off", "QC_UPDATE_CHECK": "0"}))
    with TestClient(app) as c:
        for t in threading.enumerate():
            if t.name == "qc-listing-warm":
                t.join(PATIENCE)
        c.headers["X-Quipclipper"] = "1"
        r = c.get("/api/search/folder", params={"path": [str(lib)], "query": "make it so"})
        assert r.status_code == 200 and r.json()["count"]
    assert kept == [True]
    # The same answer as a server that lists on the search itself.
    fresh = _client(tmp_path, lib).get("/api/search/folder",
                                       params={"path": [str(lib)], "query": "make it so"})
    assert fresh.json() == r.json()


def test_warming_a_listing_keeps_it_once():
    lc = folder_cache.ListingCache(min_files=2)
    builds = []

    def build(restat):
        builds.append(restat)
        return [1, 2, 3]

    lc.warm("k", build, len)
    lc.warm("k", build, len)  # kept already: not listed again
    assert builds == [True] and lc.get("k", build, len) == ([1, 2, 3], True)
    small = folder_cache.ListingCache(min_files=10)
    small.warm("s", build, len)
    assert small.get("s", lambda r: [9], len) == ([9], False)  # too small to keep


def test_listing_cache_refreshes_in_the_background():
    clock = [0.0]
    jobs = []
    lc = folder_cache.ListingCache(min_files=2, refresh_after=60, now=lambda: clock[0],
                                   background=jobs.append)
    builds = []

    def build(restat):
        builds.append(restat)
        return list(range(len(builds) + 1))

    got, kept = lc.get("k", build, len)
    assert (got, kept, builds) == ([0, 1], False, [False])
    clock[0] = 59
    assert lc.get("k", build, len) == ([0, 1], True) and not jobs
    clock[0] = 61
    assert lc.get("k", build, len) == ([0, 1], True) and len(jobs) == 1
    assert lc.get("k", build, len) == ([0, 1], True) and len(jobs) == 1  # one at a time
    jobs.pop()()
    assert builds == [False, True]
    assert lc.get("k", build, len) == ([0, 1, 2], True)
    # Too small to keep: listed afresh each time.
    small = folder_cache.ListingCache(min_files=100)
    assert small.get("s", lambda r: [1], len) == ([1], False)
    assert small.get("s", lambda r: [2], len) == ([2], False)


def test_bulk_backfill_stages_chunks_and_leaves_newer_entries(tmp_path, monkeypatch):
    from quipclipper_web import line_index as li

    monkeypatch.setattr(li, "BULK_MIN", 3)
    monkeypatch.setattr(li, "BULK_CHUNK", 4)
    files = {}
    for k in range(10):
        f = tmp_path / f"{k:02d}.json"
        f.write_text("x")
        files[f] = [Cue(index=1, start=0, end=1, text=f"word{k} make it so"),
                    Cue(index=2, start=1, end=2, text="engage")]
    order = sorted(files)
    idx = LineIndex(tmp_path / FILE_NAME)

    def read(f):
        if f == order[5]:  # meanwhile, a re-index writes entry 6 anew and deletes entry 7
            idx.add(order[6].name, [Cue(index=1, start=0, end=1, text="quokka")], stamp=7)
            order[7].unlink()
        return files[f]

    st = idx.backfill(lambda: list(order), read)
    assert st["state"] == "ready", st
    assert idx.names() == {f.name for f in order} - {order[7].name}
    pf = Prefilter("make it so", 60.0)
    got = idx.candidates(pf, idx.names(), 3)
    assert set(got) == idx.names() - {order[6].name}  # 6 holds the newer lines
    assert idx.candidates(Prefilter("quokka", 60.0), [order[6].name], 3) == {order[6].name: [(0, 0)]}
    again = LineIndex(tmp_path / FILE_NAME)  # and it is all on disk
    assert again.names() == idx.names()
    assert again.candidates(pf, again.names(), 3) == got


def test_packed_cues_round_trip(tmp_path):
    from quipclipper_web.line_index import _pack, _unpack

    cues = [Cue(index=7, start=0.1, end=1.25, text="Make it so.", speaker="Picard"),
            Cue(index=8, start=1.3333333333333333, end=2.0, text="Ünïcødé ♪ \ud800 <i>x</i>"),
            Cue(index=12, start=3.0, end=4.0, text="")]
    assert _unpack(_pack(cues)) == cues
    assert _unpack(_pack(cues), [(1, 1)]) == [None, cues[1], None]
    plain = [Cue(index=1, start=0, end=1, text="a")]
    assert _unpack(_pack(plain)) == plain
    idx = LineIndex(tmp_path / FILE_NAME)
    idx.add("a.json", cues)
    assert idx.cues("a.json", [(0, 2)]) == cues
    assert idx.cues("b.json", [(0, 0)]) is None
    idx.remove("a.json")
    assert idx.cues("a.json", [(0, 0)]) is None


def test_warm_starts_the_workers_for_a_big_index(tmp_path, monkeypatch):
    idx = LineIndex(tmp_path / FILE_NAME)
    idx.add("a.json", [Cue(index=1, start=0, end=1, text="Make it so.")])
    idx.warm()  # one entry: too small for workers
    assert idx._pool is None
    monkeypatch.setattr(LineIndex, "parallel_min", 1)
    monkeypatch.setattr(LineIndex, "_workers", 2)
    try:
        idx.warm()
        assert idx._pool is not None
        got = idx.search(Prefilter("make it so", 60), ["a.json"], limit=5, min_score=60,
                         max_span=3)
        assert [m.text for m in got["a.json"]] == ["Make it so."]
    finally:
        idx.close()
    assert idx._pool is None


# --- stopping, and searches while the index is being built ----------------------------


def _bulk_corpus(tmp_path, monkeypatch, n=10, chunk=4):
    from quipclipper_web import line_index as li

    monkeypatch.setattr(li, "BULK_MIN", 3)
    monkeypatch.setattr(li, "BULK_CHUNK", chunk)
    cache = tmp_path / "cache"
    cache.mkdir()
    files = {}
    for k in range(n):
        f = cache / f"{k:02d}.json"
        f.write_text("x")
        files[f] = [Cue(index=1, start=0, end=1, text=f"word{k} make it so"),
                    Cue(index=2, start=1, end=2, text="engage")]
    return files


def _content(path):
    """What the index holds, by name and word (ids differ from run to run)."""
    with sqlite3.connect(path) as conn:
        entries = conn.execute("SELECT name, cues, stamp, starts FROM entry ORDER BY name")
        posts = conn.execute(
            "SELECT e.name, w.text, p.cues, p.place FROM posting p "
            "JOIN entry e ON e.id = p.entry JOIN word w ON w.id = p.word ORDER BY 1, 2")
        cues = conn.execute(
            "SELECT e.name, c.data FROM cues c JOIN entry e ON e.id = c.entry ORDER BY 1")
        return entries.fetchall(), posts.fetchall(), cues.fetchall()


def test_a_stopped_bulk_backfill_ends_at_once_and_resumes(tmp_path, monkeypatch):
    files = _bulk_corpus(tmp_path, monkeypatch)
    order = sorted(files)
    whole = LineIndex(tmp_path / "whole.sqlite")
    assert whole.backfill(lambda: list(order), files.get)["state"] == "ready"

    idx = LineIndex(tmp_path / FILE_NAME)
    seen = []

    def read(f):
        seen.append(f.name)
        if len(seen) == 6:  # the second chunk's second entry
            idx.stopping.set()
        return files[f]

    st = idx.backfill(lambda: list(order), read)
    # It ended after the entry it was on; the chunk it was in is not in the index.
    assert st["state"] == "stopped" and len(seen) == 6
    assert idx.names() == {f.name for f in order[:4]}
    again = LineIndex(tmp_path / FILE_NAME)
    assert again.usable and again.names() == idx.names()
    st = again.backfill(lambda: list(order), files.get)
    assert st["state"] == "ready" and st["added"] == 6
    assert _content(tmp_path / FILE_NAME) == _content(tmp_path / "whole.sqlite")


def test_a_stop_interrupts_moving_a_chunk_in(tmp_path, monkeypatch):
    from quipclipper_web import line_index as li

    monkeypatch.setattr(li, "_STOP_STEPS", 1)
    files = _bulk_corpus(tmp_path, monkeypatch)
    order = sorted(files)
    idx = LineIndex(tmp_path / FILE_NAME)
    real = LineIndex._move_in
    moves = []

    def move(self, conn, keep, drop):
        moves.append(len(keep))
        if len(moves) == 2:
            self.stopping.set()  # as the statements begin
        real(self, conn, keep, drop)

    monkeypatch.setattr(LineIndex, "_move_in", move)
    st = idx.backfill(lambda: list(order), files.get)
    assert st["state"] == "stopped" and moves == [4, 4]
    assert idx.usable and idx.names() == {f.name for f in order[:4]}
    again = LineIndex(tmp_path / FILE_NAME)
    assert again.names() == idx.names()
    assert again.backfill(lambda: list(order), files.get)["state"] == "ready"
    assert again.names() == {f.name for f in order}


def test_a_killed_backfill_resumes_to_the_same_index(tmp_path, monkeypatch):
    """What a kill leaves is the database and its WAL as they are at that moment: a copy
    of both taken in the middle of a chunk opens, and is filled in to the same index."""
    import shutil

    files = _bulk_corpus(tmp_path, monkeypatch)
    order = sorted(files)
    monkeypatch.setattr("quipclipper_web.line_index._BATCH", 1)  # staged rows on disk
    killed = tmp_path / "killed"
    killed.mkdir()
    idx = LineIndex(tmp_path / FILE_NAME)

    def read(f):
        if f == order[6]:
            for p in tmp_path.glob(FILE_NAME + "*"):
                if not p.name.endswith("-shm"):
                    shutil.copy(p, killed / p.name)
        return files[f]

    assert idx.backfill(lambda: list(order), read)["state"] == "ready"
    with sqlite3.connect(killed / FILE_NAME) as conn:  # it was caught with a chunk staged
        assert conn.execute("SELECT count(*) FROM stage_entry").fetchone() == (2,)
    left = LineIndex(killed / FILE_NAME)
    assert left.usable and left.names() == {f.name for f in order[:4]}
    st = left.backfill(lambda: list(order), files.get)
    assert st["state"] == "ready" and st["added"] == 6
    assert _content(killed / FILE_NAME) == _content(tmp_path / FILE_NAME)


def test_a_listing_cut_short_by_a_stop_removes_nothing(tmp_path):
    idx = LineIndex(tmp_path / FILE_NAME)
    idx.add("a.json", [Cue(index=1, start=0, end=1, text="Make it so.")])

    def entries():
        idx.stopping.set()
        return []  # what SubtitleCache.auto_entries gives when stopped at its first

    st = idx.backfill(entries, lambda f: None)
    assert st["state"] == "stopped" and st["removed"] == 0 and idx.names() == {"a.json"}


def test_auto_entries_gives_up_when_stopped(tmp_path, lib):
    cache = SubtitleCache(tmp_path / "state")
    for v in sorted(lib.rglob("*.mkv")):
        cache.resolve(v)
    assert len(cache.auto_entries()) == 24
    asked = []

    def stopped():
        asked.append(1)
        return len(asked) > 3

    assert len(cache.auto_entries(stopped)) == 3


def test_close_ends_busy_workers_and_their_searches(tmp_path, monkeypatch):
    """close() doesn't wait for what the workers are on, nor for a backfill chunk."""
    import time

    from quipclipper_web.line_index import Stopping

    idx = LineIndex(tmp_path / FILE_NAME)
    idx.add("a.json", [Cue(index=1, start=0, end=1, text="Make it so.")])
    monkeypatch.setattr(LineIndex, "parallel_min", 1)
    monkeypatch.setattr(LineIndex, "_workers", 2)
    pool = idx._get_pool(2)
    busy = [pool.submit(time.sleep, 3600) for _ in range(2)]  # a search that takes for ever
    procs = list(pool._processes.values())
    assert procs
    held, release = threading.Event(), threading.Event()

    def writer():  # the backfill moving a chunk in holds the write lock
        with idx._lock:
            held.set()
            release.wait()

    t = threading.Thread(target=writer)
    t.start()
    held.wait()
    try:
        idx.close()
    finally:
        release.set()
        t.join()
    for f in busy:
        with pytest.raises(Exception):  # cancelled, or its process ended
            f.result()
    for p in procs:
        p.join()
        # Not p.exitcode: the pool's own thread may have reaped the worker first, and then
        # multiprocessing never learns the exit code. Either way the process is gone.
        with pytest.raises(ProcessLookupError):
            os.kill(p.pid, 0)
    assert idx._pool is None
    with pytest.raises(Stopping):
        idx.search(Prefilter("make it so", 60), ["a.json"], limit=5, min_score=60, max_span=3)
    assert idx._pool is None  # and none is started again


def test_a_search_in_the_servers_process_stops(tmp_path, monkeypatch):
    from quipclipper_web import line_index as li

    idx = LineIndex(tmp_path / FILE_NAME)
    for k in range(3):
        idx.add(f"{k}.json", [Cue(index=1, start=0, end=1, text="Make it so.")])
    scored = []
    real = li.search

    def spy(*a, **k):
        scored.append(1)
        idx.stopping.set()
        return real(*a, **k)

    monkeypatch.setattr(li, "search", spy)
    with pytest.raises(li.Stopping):
        idx.search(Prefilter("make it so", 60), idx.names(), limit=5, min_score=60, max_span=3)
    assert len(scored) == 1


def _app_lines(monkeypatch) -> list[LineIndex]:
    """The line indexes made from here on (an app keeps its own to itself)."""
    made = []
    real = LineIndex.__init__

    def init(self, path):
        real(self, path)
        made.append(self)

    monkeypatch.setattr(LineIndex, "__init__", init)
    return made


def _half_indexed(tmp_path, lib, monkeypatch):
    """A server whose line index has reached the ``alpha`` files and not the ``beta``
    ones, with its build still running."""
    plain = SubtitleCache(tmp_path / "state")
    for v in sorted((lib / "beta").glob("*.mkv")):
        plain.resolve(v)
    made = _app_lines(monkeypatch)
    c = _client(tmp_path, lib)
    r = c.post("/api/search/folder/index", params={"path": str(lib / "alpha")})
    assert r.status_code == 200
    assert len(made[0]) == 12
    return c, made[0]


def test_a_library_search_while_building_answers_from_the_index(tmp_path, lib, monkeypatch):
    from quipclipper_web import app as app_mod
    from quipclipper_web import line_index as li

    c, idx = _half_indexed(tmp_path, lib, monkeypatch)
    full = _search(c, lib, "make it so")
    assert full["still_indexing"] == 0 and full["files_scanned"] == 24 and not full["capped"]
    alpha = c.get("/api/search/folder", params={"path": str(lib / "alpha"),
                                                "query": "make it so"}).json()
    whole = []
    real = app_mod.engine_search

    def spy(*a, **k):
        whole.append(1)
        return real(*a, **k)

    monkeypatch.setattr(app_mod, "engine_search", spy)
    idx.status["state"] = "building"
    # Few files the index lacks: scored whole, and the answer is the complete one.
    assert _search(c, lib, "make it so") == full and len(whole) == 12
    # Too many: left out, counted, and not one file is scored whole.
    whole.clear()
    monkeypatch.setattr(li, "WHOLE_MAX", 11)
    part = _search(c, lib, "make it so")
    assert not whole
    assert part["still_indexing"] == 12 and part["capped"] is True
    assert part["files_scanned"] == 12 and part["not_indexed"] == part["changed"] == 0
    assert part["count"] == alpha["count"] > 0 and part["matches"] == alpha["matches"]
    # A query the index can't narrow down: nothing to answer from until it is built.
    none = _search(c, lib, "\u529b\u3092\u4fe1\u3058\u308d")
    assert not whole and none["still_indexing"] == 24 and none["files_scanned"] == 0
    # Built: complete again.
    idx.status["state"] = "ready"
    assert _search(c, lib, "make it so") == full


def test_searches_scoring_whole_files_take_turns_while_building(tmp_path, lib, monkeypatch):
    from quipclipper_web import app as app_mod

    c, idx = _half_indexed(tmp_path, lib, monkeypatch)
    held = []
    real = app_mod._held

    def spy(gate, check):
        held.append(gate)
        return real(gate, check)

    monkeypatch.setattr(app_mod, "_held", spy)
    _search(c, lib, "make it so")
    assert not held  # nothing is being built: no turns
    idx.status["state"] = "building"
    _search(c, lib, "make it so")
    _search(c, lib, "make it so")
    assert len(held) == 2 and held[0] is held[1]
    c.get("/api/search/folder", params={"path": str(lib / "alpha"), "query": "make it so"})
    assert len(held) == 2  # all of it from the index: no turn to wait for


def test_big_searches_take_turns_and_the_surplus_is_refused(tmp_path, lib, monkeypatch, hold):
    """Outside a build too: a query in a script without spaces, or a failed index, makes a
    library search score every file whole. One runs, a few wait, the next is a 503."""
    from concurrent.futures import ThreadPoolExecutor

    from quipclipper_web import app as app_mod
    from quipclipper_web import line_index as li

    monkeypatch.setattr(li, "WHOLE_SEARCHES", 2)  # one scoring and one waiting
    c, idx = _half_indexed(tmp_path, lib, monkeypatch)
    kanji = "\u529b\u3092\u4fe1\u3058\u308d"

    def ask(query, path=lib):
        return c.get("/api/search/folder", params={"path": str(path), "query": query})

    alone = ask(kanji).json()  # 24 files is few: no turns
    monkeypatch.setattr(li, "WHOLE_MAX", 12)

    asked, turns, go = [], threading.Semaphore(0), hold()
    held, search = app_mod._held, app_mod.engine_search

    def spy_held(gate, check):
        turns.release()  # this search has its place and is about to take its turn
        return held(gate, check)

    def slow(*a, **k):
        asked.append(threading.current_thread())
        go.wait()
        return search(*a, **k)

    monkeypatch.setattr(app_mod, "_held", spy_held)
    monkeypatch.setattr(app_mod, "engine_search", slow)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            two = [pool.submit(ask, kanji) for _ in range(2)]
            for _ in two:
                assert turns.acquire(timeout=PATIENCE)
            r = ask(kanji)
            assert r.status_code == 503 and r.headers["Retry-After"] == "30"
            assert "busy" in r.json()["detail"]
            assert len(set(asked)) <= 4  # only one of the two is scoring (4 threads)
            # What the index narrows down never waits.
            assert ask("make it so", lib / "alpha").status_code == 200
        finally:
            go.set()
        assert [f.result().json() for f in two] == [alone, alone]
    # The places are free again, and a failed index goes the same way.
    monkeypatch.setattr(idx, "_broken", True)
    assert ask("make it so").json()["files_scanned"] == 24
    assert turns.acquire(blocking=False)


def test_a_place_is_refused_when_none_is_free_and_given_back():
    from fastapi import HTTPException

    from quipclipper_web.app import _place

    places = threading.Semaphore(1)
    with _place(places):
        with pytest.raises(HTTPException) as err, _place(places):
            pass
        assert err.value.status_code == 503
    with pytest.raises(RuntimeError), _place(places):
        raise RuntimeError("the search failed")
    assert places.acquire(blocking=False)


def test_the_gate_lets_one_in_and_gives_up_on_a_stop():
    from quipclipper_web.app import _held

    gate = threading.Semaphore(1)

    def check():
        raise RuntimeError("stopping")

    with _held(gate, check):
        assert not gate.acquire(blocking=False)
        with pytest.raises(RuntimeError), _held(gate, check):
            pass
    assert gate.acquire(blocking=False)


def test_a_search_during_shutdown_is_a_503(tmp_path, lib, monkeypatch):
    c, idx = _half_indexed(tmp_path, lib, monkeypatch)
    idx.stopping.set()
    r = c.get("/api/search/folder", params={"path": str(lib), "query": "make it so"})
    assert r.status_code == 503 and r.headers["Retry-After"] == "10"


def test_shutdown_stops_the_backfill(tmp_path, lib, monkeypatch):
    plain = SubtitleCache(tmp_path / "state")
    for v in sorted(lib.rglob("*.mkv")):
        plain.resolve(v)
    made = _app_lines(monkeypatch)
    reading, seen = threading.Event(), []
    real = SubtitleCache.read_entry

    def read(self, name):
        seen.append(name)
        reading.set()
        made[0].stopping.wait()  # busy with this entry until the server is told to stop
        return real(self, name)

    monkeypatch.setattr(SubtitleCache, "read_entry", read)
    with _client(tmp_path, lib):
        assert reading.wait(PATIENCE)
    for t in threading.enumerate():  # the shutdown waits for it, but only 5 s
        if t.name == "qc-line-index":
            t.join(PATIENCE)
    assert made[0].status["state"] == "stopped" and len(seen) == 1
    assert not [t for t in threading.enumerate() if t.name == "qc-line-index"]


def test_a_stop_signal_is_told_before_the_servers_handler():
    import signal

    from quipclipper_web.app import _on_stop_signal

    calls = []
    before = signal.signal(signal.SIGTERM, lambda *_: calls.append("server"))
    try:
        server = signal.getsignal(signal.SIGTERM)
        undo = _on_stop_signal(lambda: calls.append("lines"))
        signal.raise_signal(signal.SIGTERM)
        assert calls == ["lines", "server"]
        undo()
        assert signal.getsignal(signal.SIGTERM) is server
    finally:
        signal.signal(signal.SIGTERM, before)
