"""The transcriptions someone asked for that haven't ended yet (M21), on disk.

Jobs live in memory (:mod:`.jobs`), so a restart would end every queued and running
transcription. Each request is written to ``<state dir>/transcribe-requests.json`` before
its job is queued and taken out when the job ends; what a stopped, killed or crashed server
leaves there is asked for again when it next starts. Nothing here starts a transcription:
the app re-submits the entries through the code a person's request runs.

An entry is ``{key, kind, request, redone, crashes}``:

- ``kind`` and ``request``: ``item`` or ``folder``, and that endpoint's JSON body with the
  path resolved and the mode and model filled in, so later defaults don't change it.
- ``redone``: what a ``redo`` run has heard again so far. Any other run skips what the
  transcript store has; a redo ignores the store, so without this it would start over.
- ``crashes``: how many times in a row the server died (no shutdown, no chunk finished)
  while this one ran. At :data:`MAX_CRASHES` it is dropped rather than tried for ever.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

FILE_NAME = "transcribe-requests.json"
VERSION = 1
KINDS = ("item", "folder")
MAX_CRASHES = 3


@dataclass(eq=False)
class Entry:
    """One request that hasn't ended. The methods do nothing once it was dropped, or
    replaced by a newer request for the same thing."""

    store: "RequestStore" = field(repr=False)
    key: str
    kind: str
    request: dict[str, Any]
    redone: list[tuple[float, float]] = field(default_factory=list)
    crashes: int = 0

    def began(self) -> None:
        """Its job started running."""
        self._set(crashes=self.crashes + 1)

    def heard(self, redone: list[tuple[float, float]] | None = None) -> None:
        """A chunk finished (``redone``: all a redo has heard again so far)."""
        if redone is not None:
            self._set(crashes=0, redone=[tuple(r) for r in redone])
        elif self.crashes:
            self._set(crashes=0)

    def keep(self) -> None:
        """The server is stopping under it: it stays for the next start."""
        if self.crashes:
            self._set(crashes=0)

    def drop(self) -> None:
        """It ended, or someone cancelled it."""
        self.store.drop(self)

    def _set(self, **values: Any) -> None:
        with self.store.lock:
            for name, value in values.items():
                setattr(self, name, value)
            if self.store.entries.get(self.key) is self:
                self.store.write()

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "kind": self.kind, "request": self.request,
                "redone": [list(r) for r in self.redone], "crashes": self.crashes}

    @classmethod
    def from_json(cls, store: "RequestStore", d: Any) -> "Entry":
        """Raises ValueError, TypeError or KeyError for anything but an entry."""
        if d["kind"] not in KINDS or not isinstance(d["key"], str) \
                or not isinstance(d["request"], dict):
            raise ValueError("not a request")
        return cls(store, d["key"], d["kind"], d["request"],
                   redone=[(float(a), float(b)) for a, b in d.get("redone") or []],
                   crashes=int(d.get("crashes") or 0))


class RequestStore:
    """The entries, oldest first. Every change rewrites the file atomically (temp file +
    rename). A file that can't be written costs the carrying on, never the transcription."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / FILE_NAME
        self.lock = threading.RLock()
        self.entries: dict[str, Entry] = {}
        for raw in self._read():
            try:
                entry = Entry.from_json(self, raw)
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                log.warning("dropped an unreadable transcription request from %s: %r",
                            self.path, exc)
                continue
            self.entries[entry.key] = entry

    def _read(self) -> list:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data["version"] != VERSION or not isinstance(data["requests"], list):
                raise ValueError("not this version's format")
            return data["requests"]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            log.warning("can't read the unfinished transcriptions in %s: %r", self.path, exc)
            return []

    def list(self) -> list[Entry]:
        with self.lock:
            return list(self.entries.values())

    def stopped(self) -> None:
        """The server is shutting down in order: no request on record saw it die."""
        with self.lock:
            if any(e.crashes for e in self.entries.values()):
                for e in self.entries.values():
                    e.crashes = 0
                self.write()

    def has(self, entry: Entry) -> bool:
        return self.entries.get(entry.key) is entry

    def add(self, key: str, kind: str, request: dict[str, Any],
            left: Entry | None = None) -> Entry:
        """Record a request about to be queued. ``left``, the last run's record it carries
        on, or else one still here under ``key``, hands over how far its redo got (it is the
        same request, unfinished) and goes."""
        with self.lock:
            old = left or self.entries.get(key)
            if left is not None and self.has(left) and left.key != key:
                del self.entries[left.key]
            entry = Entry(self, key, kind, request, redone=list(old.redone) if old else [],
                          crashes=old.crashes if old else 0)
            self.entries[key] = entry
            self.write()
            return entry

    def drop(self, entry: Entry) -> None:
        with self.lock:
            if self.entries.get(entry.key) is entry:
                del self.entries[entry.key]
                self.write()

    def write(self) -> None:
        """Write the file. Call with ``lock`` held."""
        body = {"version": VERSION, "requests": [e.to_json() for e in self.entries.values()]}
        # One name, so a write the process died in is overwritten by the next, not left.
        tmp = self.path.with_name(FILE_NAME + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(body), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            log.warning("can't save the unfinished transcriptions in %s: %s", self.path, exc)
