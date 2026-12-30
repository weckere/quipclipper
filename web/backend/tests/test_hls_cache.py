"""The bound on the player's HLS segments on disk (hls_cache): a size cap with the least
recently used going first, idle streams on a timer, and never what is playing.

Deterministic: the clock is a number the test sets, the files are small fakes with set
sizes and times, and no test waits for the timer."""

from __future__ import annotations

import asyncio
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from quipclipper_web import hls_cache
from quipclipper_web.app import create_app
from quipclipper_web.config import Settings
from test_hls_segments import INIT, _playlist, _uris, env  # noqa: F401 (env: a fixture)
from waits import PATIENCE

NOW = 2_000_000_000.0
LONG_AGO = NOW - 3600                    # past IN_USE, within IDLE


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def cache(tmp_path, clock):
    forgotten: list[str] = []
    c = hls_cache.HlsCache(tmp_path / "hls", 100, forget=forgotten.append, clock=clock)
    c.forgotten = forgotten
    return c


def _put(cache, token: str, name: str, size: int, at: float):
    f = cache.root / token / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(b"x" * size)
    os.utime(f, (at, at))
    return f


def _stream(cache, token: str, at: float = LONG_AGO):
    _put(cache, token, hls_cache.PLAN, 0, at)
    return _put(cache, token, "init.mp4", 0, at)


def _left(cache, token: str) -> list[str]:
    return sorted(f.name for f in (cache.root / token).glob("*.m4s"))


# --- the size cap ----------------------------------------------------------------------


def test_nothing_is_removed_within_the_cap(cache):
    _stream(cache, "a")
    for j in range(4):
        _put(cache, "a", f"{j:05d}.m4s", 25, LONG_AGO + j)
    cache.sweep()
    assert len(_left(cache, "a")) == 4


def test_the_least_recently_used_go_first_across_streams(cache):
    _stream(cache, "a")
    _stream(cache, "b")
    _put(cache, "a", "00000.m4s", 40, LONG_AGO + 1)
    _put(cache, "b", "00000.m4s", 40, LONG_AGO + 2)
    _put(cache, "a", "00001.m4s", 40, LONG_AGO + 3)
    _put(cache, "b", "00001.m4s", 40, LONG_AGO + 4)
    cache.sweep()                                        # 160 → 80, no more than needed
    assert _left(cache, "a") == ["00001.m4s"] and _left(cache, "b") == ["00001.m4s"]
    assert (cache.root / "a" / "init.mp4").is_file()


def test_a_segment_served_again_counts_from_then_not_from_its_cut(cache, clock):
    _stream(cache, "a")
    for j in range(3):
        _put(cache, "a", f"{j:05d}.m4s", 50, LONG_AGO + j)
    clock.now = NOW - 1000
    cache.use("a", [0])                                  # the oldest cut, seen again
    clock.now = NOW
    cache.sweep()
    assert _left(cache, "a") == ["00000.m4s", "00002.m4s"]


def test_what_is_playing_stays_even_over_the_cap(cache):
    _stream(cache, "a")
    for j in range(6):
        _put(cache, "a", f"{j:05d}.m4s", 80, LONG_AGO + j)
    cache.use("a", [2, 3, 4])                            # just served, and asked for next
    cache.sweep()
    assert _left(cache, "a") == ["00002.m4s", "00003.m4s", "00004.m4s"]


def test_a_segment_being_written_is_left_alone_and_a_dead_ones_leftover_is_not(cache):
    _stream(cache, "a")
    writing = _put(cache, "a", "00007.cut", 500, NOW - 1)
    just_cut = _put(cache, "a", "00006.m4s", 80, NOW - 1)
    dead = _put(cache, "a", "00001.cut", 500, LONG_AGO)
    cache.sweep()
    assert writing.is_file() and just_cut.is_file() and not dead.exists()


def test_a_request_between_the_choice_and_the_removal_keeps_the_segment(cache):
    _stream(cache, "a")
    seg = _put(cache, "a", "00001.m4s", 500, LONG_AGO)
    pick = cache._remove

    def asked_for_first(f, now):
        cache.use("a", [1])                              # the player got there first
        return pick(f, now)

    cache._remove = asked_for_first
    cache.sweep()
    assert seg.is_file()


# --- idle streams ----------------------------------------------------------------------


def test_an_idle_stream_loses_its_media_and_keeps_its_plan(cache, clock):
    _stream(cache, "old", NOW - hls_cache.IDLE - 1)
    _put(cache, "old", "00000.m4s", 1, NOW - hls_cache.IDLE - 1)
    _stream(cache, "new", NOW - hls_cache.IDLE + 1)
    _put(cache, "new", "00000.m4s", 1, NOW - hls_cache.IDLE - 1)
    cache.sweep()
    assert [f.name for f in (cache.root / "old").iterdir()] == [hls_cache.PLAN]
    assert _left(cache, "new") == ["00000.m4s"] and cache.forgotten == []
    clock.now += hls_cache.PLAN_IDLE
    cache.sweep()
    assert list(cache.root.iterdir()) == [] and sorted(cache.forgotten) == ["new", "old"]


def test_use_is_remembered_over_a_restart(cache, clock):
    _stream(cache, "a", NOW - hls_cache.IDLE - 1)
    seg = _put(cache, "a", "00000.m4s", 1, NOW - hls_cache.IDLE - 1)
    cache.use("a")
    again = hls_cache.HlsCache(cache.root, 100, clock=clock)
    again.sweep()
    assert seg.is_file()


def test_a_folder_without_a_plan_goes_once_idle(cache):
    _put(cache, "x", "00000.m4s", 1, NOW)
    os.utime(cache.root / "x", (NOW, NOW))
    cache.sweep()
    assert (cache.root / "x").is_dir()
    os.utime(cache.root / "x", (NOW - hls_cache.IDLE - 1,) * 2)
    cache.sweep()
    assert not (cache.root / "x").exists()


def test_no_folder_yet_is_fine(cache):
    cache.sweep()


def test_the_timer_sweeps_at_once_and_then_every_interval(cache, monkeypatch):
    seen: list = []
    monkeypatch.setattr(cache, "sweep", lambda: seen.append("sweep"))

    async def sleep(s):
        seen.append(s)
        if len(seen) == 4:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cache.run(sleep))
    assert seen == ["sweep", hls_cache.SWEEP_EVERY] * 2


# --- in the app ------------------------------------------------------------------------


def test_the_setting():
    assert Settings.from_env({}).hls_cache_bytes == 10240 << 20
    assert Settings.from_env({"QC_HLS_CACHE_MB": "5"}).hls_cache_bytes == 5 << 20
    assert Settings.from_env({"QC_HLS_CACHE_MB": "0"}).hls_cache_bytes == 0


def test_the_server_starts_the_timer(tmp_path, monkeypatch):
    started = threading.Event()

    async def run(self):
        started.set()

    monkeypatch.setattr(hls_cache.HlsCache, "run", run)
    settings = Settings.from_env({"QC_CLIPS_DIR": str(tmp_path), "QC_UPDATE_CHECK": "0",
                                  "QC_STATE_DIR": str(tmp_path / "state"),
                                  "QC_INDEX_CHECK_INTERVAL": "0"})
    with TestClient(create_app(settings)):
        assert started.wait(PATIENCE)


@pytest.fixture
def played(env):  # noqa: F811
    """The app of test_hls_segments with its cache's clock in the test's hands, a day
    ahead of the real one: the files' own times never count as recent."""
    env.cache = env.c.app.state.hls_cache
    env.clock = env.cache.clock = Clock(time.time() + 86400)
    return env


def _seg(env, uri: str):  # noqa: F811
    return env.cache.root / uri.split("/")[4] / uri.split("/")[5]


def test_a_cut_enforces_the_cap_and_a_removed_segment_is_cut_again(played):
    played.cache.max_bytes = 0
    uris = _uris(_playlist(played))
    assert played.c.get(uris[5]).status_code == 200
    assert _seg(played, uris[5]).is_file()               # over the cap, but playing
    played.clock.now += hls_cache.IN_USE + 1
    assert played.c.get(uris[20]).status_code == 200     # its cut sweeps
    assert not _seg(played, uris[5]).exists() and _seg(played, uris[20]).is_file()
    r = played.c.get(uris[5])
    assert r.status_code == 200 and r.content and _seg(played, uris[5]).is_file()


def test_a_player_paused_past_the_idle_limit_plays_on(played):
    uris = _uris(_playlist(played))
    played.c.get(uris[5])
    played.clock.now += hls_cache.IDLE + 1
    played.cache.sweep()
    assert not _seg(played, uris[5]).exists()
    assert played.c.get(uris[6]).status_code == 200
    assert played.c.get(uris[0].rsplit("/", 1)[0] + "/init.mp4").content == INIT
    played.clock.now += hls_cache.PLAN_IDLE + 1          # a week on, the stream is gone
    played.cache.sweep()
    assert played.c.get(uris[6]).status_code == 404
    assert _uris(_playlist(played)) == uris              # opened again: the same stream
    assert played.c.get(uris[6]).status_code == 200
