"""The disk use of the player's HLS segments, bounded (D-166; :mod:`hls_segments`).

Every segment cut is kept under ``<state>/hls/<token>/`` so that a seek back, a second
viewer or a reload costs nothing. A copied 4K film is tens of GB of them. :meth:`sweep`
keeps that in bounds two ways:

- **Size.** Over ``max_bytes`` in all, the least recently used segments go first, whichever
  stream they are of: what was watched longest ago.
- **Age.** A stream nobody has asked anything of for :data:`IDLE` loses all its media.

It runs after every cut and on a timer (:meth:`run`), so the bound holds during one long
film and when nobody opens anything afterwards.

**What is playing is never touched.** Asking for a segment marks it *and* the ones a player
asks for next as used (:meth:`use`), and nothing used, or written, in the last
:data:`IN_USE` seconds is removed. So the total may pass the cap by what the streams playing
now cover in that time.

**No race with a cut or a reply.** A cut writes ``NNNNN.cut`` and ``.tmp`` files, which are
in use by the same rule while they grow, and renames the finished segment into place. A
reply marks its segment before looking for the file, and the sweep checks the mark and
unlinks under the same lock: either the file stays, or the reply finds it gone and cuts it
again. A reply already sending keeps its open file.

**Nothing removed is lost.** The stream's ``plan.json`` stays for :data:`PLAN_IDLE`, so a
player paused overnight still gets its segments: they are cut again.

``plan.json``'s mtime is when the stream was last used, so ages survive a restart; a
segment's last use falls back to when it was cut.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

IN_USE = 300.0               # s: a segment used this recently is part of what is playing
IDLE = 2 * 3600.0            # s without a request: the stream's media goes
PLAN_IDLE = 7 * 86400.0      # s without a request: the stream itself goes (a 404 after)
SWEEP_EVERY = 600.0          # s between the timed sweeps
PLAN = "plan.json"
_SEGMENT = re.compile(r"^\d{5}\.(m4s|cut|tmp)$")    # .cut, .tmp: a killed server's leftovers


class HlsCache:
    """Which segments under ``root`` were used when, and the removal of the rest.
    Safe to call from any thread. ``forget`` is told each stream removed outright."""

    def __init__(self, root: Path, max_bytes: int,
                 forget: Callable[[str], object] = lambda _token: None,
                 clock: Callable[[], float] = time.time):
        self.root = root
        self.max_bytes = max_bytes
        self.clock = clock
        self._forget = forget
        self._used: dict[str, dict[str, float]] = {}    # token -> file name -> last use
        self._lock = threading.Lock()                   # the marks, and each removal
        self._sweeping = threading.Lock()               # one sweep at a time

    def use(self, token: str, segments: Iterable[int] = ()) -> None:
        """Mark the stream, and these segments of it, as used now. Call it before looking
        for their files."""
        now = self.clock()
        with self._lock:
            marks = self._used.setdefault(token, {})
            marks[PLAN] = now
            for j in segments:
                marks[f"{j:05d}.m4s"] = now
            with contextlib.suppress(OSError):
                os.utime(self.root / token / PLAN, (now, now))

    def sweep(self) -> None:
        """Remove idle streams' media, then the least recently used segments over the cap."""
        with self._sweeping:
            now = self.clock()
            total = 0
            found: list[tuple[float, int, Path]] = []
            for d in self._dirs():
                idle = now - self._stream_used(d)
                if idle > IDLE:
                    self._expire(d, now, whole=idle > PLAN_IDLE)
                for f, st in _files(d):
                    total += st.st_size
                    if _SEGMENT.match(f.name) and st.st_size:
                        found.append((self._file_used(f, st), st.st_size, f))
            found.sort(key=lambda x: x[0])
            for used, size, f in found:
                if total <= self.max_bytes or now - used < IN_USE:
                    break
                if self._remove(f, now):
                    total -= size

    async def run(self, sleep=asyncio.sleep) -> None:
        """Sweep now (what an earlier run left) and every :data:`SWEEP_EVERY` seconds."""
        while True:
            await asyncio.to_thread(self.sweep)
            await sleep(SWEEP_EVERY)

    def _dirs(self) -> list[Path]:
        try:
            return [d for d in self.root.iterdir() if d.is_dir()]
        except OSError:
            return []

    def _stream_used(self, d: Path) -> float:
        """When the stream was last asked for anything (a dir without a plan: changed)."""
        at = self._used.get(d.name, {}).get(PLAN, 0.0)
        for f in (d / PLAN, d):
            with contextlib.suppress(OSError):
                return max(at, f.stat().st_mtime)
        return at

    def _file_used(self, f: Path, st: os.stat_result) -> float:
        return max(self._used.get(f.parent.name, {}).get(f.name, 0.0), st.st_mtime)

    def _remove(self, f: Path, now: float) -> bool:
        """Unlink ``f`` unless it has been used or written meanwhile."""
        with self._lock:
            try:
                if now - self._file_used(f, f.stat()) < IN_USE:
                    return False
                f.unlink()
            except OSError:
                return False
            self._used.get(f.parent.name, {}).pop(f.name, None)
            return True

    def _expire(self, d: Path, now: float, whole: bool) -> None:
        """An idle stream's media, file by file so that a request in between stops it;
        with ``whole``, or when there is no plan to keep it for, the stream too."""
        whole = whole or not (d / PLAN).is_file()
        for f, _st in _files(d):
            with self._lock:
                if now - self._used.get(d.name, {}).get(PLAN, 0.0) <= IDLE:
                    return
                if f.name != PLAN:
                    with contextlib.suppress(OSError):
                        f.unlink()
        with self._lock:
            if now - self._used.get(d.name, {}).get(PLAN, 0.0) <= IDLE:
                return
            self._used.pop(d.name, None)
            if whole:
                with contextlib.suppress(OSError):
                    (d / PLAN).unlink(missing_ok=True)
                    d.rmdir()
                self._forget(d.name)


def _files(d: Path) -> list[tuple[Path, os.stat_result]]:
    out = []
    with contextlib.suppress(OSError):
        for f in d.iterdir():
            with contextlib.suppress(OSError):
                out.append((f, f.stat()))
    return out
