"""A search hit says which subtitles its line came from: ``source`` with ``track`` (an
embedded track's s:N) or ``sidecar`` (a subtitle file's name), the same from a folder
search (through the line index or line by line) and a single file's. A cache entry written
before the source was recorded gets it without a probe, an extraction or a rewrite.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quipclipper.models import Cue
from quipclipper.subtitles import ResolvedSubtitles, sidecar_source
from quipclipper_web import sub_cache as sub_cache_mod
from quipclipper_web.app import create_app
from quipclipper_web.config import Settings
from quipclipper_web.sub_cache import SubtitleCache
from waits import PATIENCE

LINE = "You're gonna need a bigger boat."
FIELDS = ("source", "track", "sidecar")
SRT = "1\n00:00:01,000 --> 00:00:03,000\n{}\n"


def _fields(hit: dict) -> dict:
    return {k: hit[k] for k in FIELDS if k in hit}


@pytest.fixture
def media(tmp_path, monkeypatch):
    """``embedded.mkv`` (auto-selection lands on s:2) and ``side.mkv`` with a sidecar."""
    root = tmp_path / "media"
    root.mkdir()
    (root / "embedded.mkv").write_bytes(b"")
    (root / "side.mkv").write_bytes(b"")
    (root / "side.en.srt").write_text(SRT.format(LINE))
    real = sub_cache_mod.resolve_subtitles

    def resolve(*, subs, video, track, langs):
        if Path(video).name != "embedded.mkv":
            return real(subs=subs, video=video, track=track, langs=langs)
        n = 2 if track is None else track
        text = LINE if n == 2 else f"Another language, track {n}."
        return ResolvedSubtitles([Cue(1, 1.0, 3.0, text)], None, n)

    monkeypatch.setattr(sub_cache_mod, "resolve_subtitles", resolve)
    return root


def _client(tmp_path, media, **env) -> TestClient:
    c = TestClient(create_app(Settings.from_env({
        "QC_MEDIA_ROOTS": str(media), "QC_STATE_DIR": str(tmp_path / "state"),
        "QC_INDEX_CHECK_INTERVAL": "0", "QC_TRANSCRIBE": "off", **env})))
    c.headers["X-Quipclipper"] = "1"
    return c


def _folder(c, media, **kw) -> dict[str, dict]:
    r = c.get("/api/search/folder", params={"path": str(media), "query": LINE, **kw})
    assert r.status_code == 200, r.text
    return {h["file"]: h for h in r.json()["matches"]}


def _one(c, path, **kw) -> dict:
    r = c.get("/api/search", params={"path": str(path), "query": LINE, **kw})
    assert r.status_code == 200, r.text
    return r.json()["matches"][0]


def _make_old(state: Path) -> dict[str, bytes]:
    """Strip the recorded source from every entry, as an older version wrote them."""
    out = {}
    for f in (state / "sub_cache").glob("*.json"):
        data = json.loads(f.read_text())
        data.pop("from", None)
        f.write_text(json.dumps(data))
        out[f.name] = f.read_bytes()
    return out


EMBEDDED = {"source": "embedded", "track": 2}
SIDECAR = {"source": "sidecar", "sidecar": "side.en.srt"}


def test_a_hit_names_its_track_or_sidecar_on_every_path(tmp_path, media):
    c = _client(tmp_path, media)
    assert c.post("/api/search/folder/index", params={"path": str(media)}).status_code == 200
    assert c.get("/api/search/line-index").json()["entries"] == 2
    indexed = _folder(c, media)
    assert _fields(indexed["embedded.mkv"]) == EMBEDDED
    assert _fields(indexed["side.mkv"]) == SIDECAR
    assert _fields(_one(c, media / "embedded.mkv")) == EMBEDDED
    assert _fields(_one(c, media / "side.mkv")) == SIDECAR
    # A track asked for is the one named, sidecar or not.
    assert _fields(_one(c, media / "embedded.mkv", track=2)) == EMBEDDED


def test_a_line_by_line_search_gives_the_same_hits(tmp_path, media, monkeypatch):
    c = _client(tmp_path, media)
    c.post("/api/search/folder/index", params={"path": str(media)})
    indexed = _folder(c, media)
    monkeypatch.setattr("quipclipper_web.line_index.LineIndex.search", lambda *a, **k: None)
    assert _folder(c, media) == indexed


def test_an_old_entry_gets_its_source_without_reading_the_media(tmp_path, media, monkeypatch):
    c = _client(tmp_path, media)
    c.post("/api/search/folder/index", params={"path": str(media)})
    # Another track opened by hand has a copy too, with other cues: it isn't the source.
    c.get("/api/items/subtitles", params={"path": str(media / "embedded.mkv"), "track": 0})
    before = _make_old(tmp_path / "state")

    def forbidden(*a, **k):
        raise AssertionError("a search must not probe or extract")

    monkeypatch.setattr(sub_cache_mod, "resolve_subtitles", forbidden)
    monkeypatch.setattr(sub_cache_mod, "list_embedded_tracks", forbidden)
    hits = _folder(c, media)
    assert _fields(hits["embedded.mkv"]) == EMBEDDED
    assert _fields(hits["side.mkv"]) == SIDECAR
    assert _fields(_one(c, media / "embedded.mkv")) == EMBEDDED
    # The entries are left as they were, so the line index has nothing to do again.
    assert {f.name: f.read_bytes()
            for f in (tmp_path / "state" / "sub_cache").glob("*.json")} == before


def test_an_old_entry_with_no_telling_copy_says_nothing(tmp_path, media):
    video = media / "embedded.mkv"
    cache = SubtitleCache(tmp_path / "state")
    cues = cache.resolve(video)
    _make_old(tmp_path / "state")
    # Two tracks with the same cues: either could be the one.
    cache._write(cache._cache_path(video, 5), video, cues, 5)
    assert cache.source(video) == {}
    # No copy under a track's number at all.
    for t in (2, 5):
        cache._cache_path(video, t).unlink()
    assert cache.source(video) == {}
    # Re-reading the file records it.
    cache.resolve(video, fresh=True)
    assert cache.source(video) == EMBEDDED


# --- what was worked out is kept (sub_sources.json) ------------------------------------------

def _old_library(tmp_path, media) -> Path:
    """Both files indexed, their entries as an older version wrote them, no sources file.
    Returns the sources file's path."""
    c = _client(tmp_path, media)
    c.post("/api/search/folder/index", params={"path": str(media)})
    _make_old(tmp_path / "state")
    store = tmp_path / "state" / sub_cache_mod.SOURCES_FILE
    store.unlink(missing_ok=True)
    return store


def _no_entry_reads(monkeypatch):
    def forbidden(*a, **k):
        raise AssertionError("an entry was opened to name its source")

    monkeypatch.setattr(SubtitleCache, "_stored_head", staticmethod(forbidden))
    monkeypatch.setattr(SubtitleCache, "_raw_cues", staticmethod(forbidden))


def test_after_a_restart_a_search_opens_no_entry_for_the_source(tmp_path, media, monkeypatch):
    store = _old_library(tmp_path, media)
    first = _folder(_client(tmp_path, media), media)
    assert store.exists()
    _no_entry_reads(monkeypatch)
    again = _folder(_client(tmp_path, media), media)
    assert again == first
    assert _fields(again["embedded.mkv"]) == EMBEDDED
    assert _fields(again["side.mkv"]) == SIDECAR


def test_the_server_works_the_sources_out_when_it_starts(tmp_path, media, monkeypatch):
    store = _old_library(tmp_path, media)
    app = create_app(Settings.from_env({
        "QC_MEDIA_ROOTS": str(media), "QC_STATE_DIR": str(tmp_path / "state"),
        "QC_INDEX_CHECK_INTERVAL": "0", "QC_TRANSCRIBE": "off", "QC_UPDATE_CHECK": "0"}))
    with TestClient(app) as c:
        for t in threading.enumerate():
            if t.name == "qc-listing-warm":
                t.join(PATIENCE)
                assert not t.is_alive()
        assert len(json.loads(store.read_text())["entries"]) == 2
        _no_entry_reads(monkeypatch)
        hits = _folder(c, media)
    assert _fields(hits["embedded.mkv"]) == EMBEDDED
    assert _fields(hits["side.mkv"]) == SIDECAR


def test_a_changed_entry_is_not_answered_from_its_old_record(tmp_path, media):
    video = media / "embedded.mkv"
    cache = SubtitleCache(tmp_path / "state")
    cues = cache.resolve(video)
    entry = cache._cache_path(video)
    assert cache.source(video) == EMBEDDED
    cache.save_sources()
    # Written again under the same name while no server had the record loaded.
    before = entry.stat().st_mtime_ns
    entry.write_text(entry.read_text().replace('"track": 2', '"track": 7'))
    os.utime(entry, ns=(before + 10**9, before + 10**9))
    later = SubtitleCache(tmp_path / "state")
    assert later.source(video) == {"source": "embedded", "track": 7}
    # And by the cache itself: the record goes with the write, whatever the mtime.
    later._write(entry, video, cues, None, source={"source": "embedded", "track": 4})
    os.utime(entry, ns=(before + 10**9, before + 10**9))
    assert later.source(video) == {"source": "embedded", "track": 4}


def test_a_renamed_sidecar_is_named_as_it_is_now(tmp_path, media):
    _old_library(tmp_path, media)
    video = media / "side.mkv"
    cache = SubtitleCache(tmp_path / "state")
    assert cache.source(video) == SIDECAR
    cache.save_sources()
    (media / "side.en.srt").rename(media / "side.eng.srt")  # same mtime: same entry
    for c in (cache, SubtitleCache(tmp_path / "state")):
        assert c.source(video) == {"source": "sidecar", "sidecar": "side.eng.srt"}


@pytest.mark.parametrize("text", ["", "{", "[]", '{"version": 99, "entries": {}}',
                                  '{"version": 1, "entries": {"x.json": 3}}',
                                  '{"version": 1, "entries": []}'])
def test_a_damaged_sources_file_is_made_again(tmp_path, media, text):
    store = _old_library(tmp_path, media)
    store.write_text(text)
    cache = SubtitleCache(tmp_path / "state")
    assert cache.source(media / "embedded.mkv") == EMBEDDED
    cache.save_sources()
    assert len(json.loads(store.read_text())["entries"]) == 1


def test_records_of_entries_that_are_gone_are_dropped(tmp_path, media):
    store = _old_library(tmp_path, media)
    cache = SubtitleCache(tmp_path / "state")
    files = [(media / "embedded.mkv", []), (media / "side.mkv", [media / "side.en.srt"])]
    cache.learn_sources(files)
    entry = cache._cache_path(media / "embedded.mkv")
    assert entry.name in json.loads(store.read_text())["entries"]
    entry.unlink()
    SubtitleCache(tmp_path / "state").learn_sources(files)
    assert set(json.loads(store.read_text())["entries"]) == {
        cache._cache_path(media / "side.mkv").name}


def test_working_the_sources_out_can_be_stopped_and_goes_on(tmp_path, media):
    store = _old_library(tmp_path, media)
    ticks = []

    def tick():
        ticks.append(1)
        if len(ticks) == 2:
            raise RuntimeError("stopping")

    files = [(media / "embedded.mkv", []), (media / "side.mkv", [media / "side.en.srt"])]
    with pytest.raises(RuntimeError):
        SubtitleCache(tmp_path / "state").learn_sources(files, tick)
    assert len(json.loads(store.read_text())["entries"]) == 1  # what it had is kept
    SubtitleCache(tmp_path / "state").learn_sources(files)
    assert len(json.loads(store.read_text())["entries"]) == 2


def test_the_head_still_reads_with_the_source_in_it(tmp_path, media):
    cache = SubtitleCache(tmp_path / "state")
    video = media / "side.mkv"
    cache.resolve(video)
    entry = cache._cache_path(video)
    assert cache._stored_track(entry) == "auto"
    assert cache._stored_video(entry) == str(video)
    assert cache._stored_source(entry) == SIDECAR
    assert [x.text for x in cache.cached(video)] == [LINE]
    assert cache.source(media / "gone.mkv") == {}  # not indexed


def test_a_machine_line_says_so_and_names_no_track(tmp_path, media, monkeypatch):
    monkeypatch.setattr("quipclipper_web.app.stt.machine_cues", lambda *a, **k: [
        Cue(1, 60.0, 62.0, "Smile, you son of a gun.", source="machine")])
    monkeypatch.setattr("quipclipper_web.app.stt.find_machine_sidecars",
                        lambda p, siblings=None: [Path(p).with_suffix(".whisper.srt")])
    c = _client(tmp_path, media, QC_TRANSCRIBE="1")
    c.post("/api/search/folder/index", params={"path": str(media)})
    for hit in (_folder(c, media, query="Smile, you son of a gun")["embedded.mkv"],
                _one(c, media / "embedded.mkv", query="Smile, you son of a gun")):
        assert hit["machine"] is True
        assert _fields(hit) == {"source": "machine"}
    # The same file's subtitle lines still name their track.
    assert _fields(_folder(c, media)["embedded.mkv"]) == EMBEDDED


def test_a_name_that_is_not_utf8_can_go_into_json():
    got = sidecar_source(Path("/m/film.fran\udce7ais.srt"))
    assert got["sidecar"] == "film.fran?ais.srt"


# --- the web UI's hit rows ---------------------------------------------------------------

APP_JS = Path(__file__).resolve().parents[2] / "frontend" / "app.js"


@pytest.mark.skipif(not APP_JS.exists() or shutil.which("node") is None,
                    reason="needs web/frontend and node")
def test_a_hits_time_says_where_the_line_came_from():
    js = APP_JS.read_text()
    fns = [re.search(rf"^function {n}\(.*?^}}", js, re.M | re.S).group(0)
           for n in ("hitTimeHtml", "escapeHtml")]
    t = {"start_ts": "a", "end_ts": "b"}
    hits = [{**t, **EMBEDDED}, {**t, "source": "sidecar", "sidecar": 'x".srt'},
            {**t, "source": "machine"}, t]
    out = subprocess.run(["node", "-e", 'const MACHINE_TITLE = "auto";\n' + "\n".join(fns)
                          + f"\nconsole.log(JSON.stringify({json.dumps(hits)}"
                            '.map((h) => hitTimeHtml(h, "hit-time"))))'],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [
        '<span class="hit-time" title="From subtitle track s:2 in the file">a – b</span>',
        '<span class="hit-time" title="From the subtitle file x&quot;.srt">a – b</span>',
        '<span class="hit-time" title="auto">a – b</span>',
        '<span class="hit-time">a – b</span>']
    assert js.count("hitTimeHtml(") == 3  # the library's rows and the Matches tab's
