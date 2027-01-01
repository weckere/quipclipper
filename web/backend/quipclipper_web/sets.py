"""Hosted LeadStinger sets (M28): sets the server keeps, that apps pull and push.

A hosted set IS a LeadStinger set file (``.lsset``, format ``leadstinger-set`` version 3,
LeadStinger's ``src/setfile.rs`` and ``starter/README.md``) holding one set, kept unpacked
in ``state_dir/sets/<id>/``::

    set.json        {id, revision, created, updated, manifest_sha256}
    manifest.json   the LeadStinger manifest: {"format", "version", ..., "sets": [one set]}
    media/          every clip and picture, named <sha256>.<ext> by its content
    theme/<name>/   the user theme the set file carried, if any (``theme_file``)

so the folder is itself a valid LeadStinger starter pack. The manifest's ``file`` and
``picture`` fields name ``media/<sha256>.<ext>``; every other field, known or not, is kept
as it came (the server never drops what it doesn't model). Each change that touches the
manifest adds 1 to ``revision``; a writer names the revision it started from
(``base_revision``) and a stale one is refused (:class:`Conflict`), so two editors never
overwrite each other silently. Files are written beside their final name and renamed into
place; a whole set is built in a staging folder and swapped in, so a reader never sees half
of one.

An action's targets in another set of the uploaded file become links to that hosted set
(``setlinks.py``), which :meth:`SetStore.export` turns back into places in the file when it
writes the linked sets with it.

Uploads are zip files from other machines, so nothing in one is trusted: only the files the
manifest names are read, never extracted by their own names, and the bytes really read
count against :class:`Limits` (a zip bomb stops at the cap, whatever its headers claim).
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import threading
import time
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable

from . import setlinks
from .lsset import safe_name

FORMAT = "leadstinger-set"
VERSION = 3
STARTER_FORMAT = "leadstinger-starter"
EXTENSION = ".lsset"

MANIFEST = "manifest.json"
META = "set.json"
MEDIA = "media"
THEME = "theme"

_ID = re.compile(r"^[0-9a-f]{16}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_NAME = re.compile(r"^([0-9a-f]{64})\.([a-z0-9]{1,8})$")
_EXT = re.compile(r"^[a-z0-9]{1,8}$")
# Files a zip tool adds that no manifest names.
_JUNK = ("__MACOSX", ".DS_Store")
_CHUNK = 1 << 20

# Stored, not deflated, in a downloaded set file: already compressed.
_RAW = {"wav", "aif", "aiff"}


@dataclass(frozen=True)
class Limits:
    """What one upload may hold (QC_SETS_MAX_MB sets ``max_bytes``)."""

    max_bytes: int = 2048 << 20       # the upload, and everything read out of it
    max_entries: int = 20_000         # files in one zip
    max_manifest_bytes: int = 16 << 20
    max_sets: int = 100               # sets in one uploaded file
    max_tiles: int = 2_000            # tiles in one set


class SetError(Exception):
    """A request the store refuses; ``status`` is the HTTP status it answers."""

    status = 422


class NotFound(SetError):
    status = 404


class TooLarge(SetError):
    status = 413


class Unsupported(SetError):
    status = 415


class Conflict(SetError):
    """``base_revision`` is not the set's revision: someone else changed it first."""

    status = 409

    def __init__(self, set_id: str, revision: int, base: int):
        super().__init__(f"Set {set_id} is at revision {revision}, not {base}: it was "
                         "changed since you read it. Read it again, then retry.")
        self.revision = revision


def iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def check_name(value) -> str:
    """A set name as LeadStinger shows it: 1-80 characters, trimmed, no control or
    invisible characters."""
    if not isinstance(value, str):
        raise SetError("name must be text")
    name = value.strip()
    if not 1 <= len(name) <= 80:
        raise SetError("name must be 1 to 80 characters")
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in name):
        raise SetError("name must not hold control or invisible characters")
    return name


def check_ext(value: str | None) -> str | None:
    if value is None:
        return None
    ext = value.lower().lstrip(".")
    if not _EXT.match(ext):
        raise SetError("ext must be 1 to 8 letters or digits, e.g. flac")
    return ext


def sniff_ext(head: bytes) -> str | None:
    """The file type from its first bytes: the audio LeadStinger plays and the pictures it
    shows. None when it's none of them."""
    if head.startswith(b"fLaC"):
        return "flac"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return "aiff"
    if head.startswith(b"OggS"):
        return "ogg"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def media_type(name: str) -> str:
    ext = name.rsplit(".", 1)[-1]
    known = {"flac": "audio/flac", "wav": "audio/wav", "aif": "audio/aiff",
             "aiff": "audio/aiff", "ogg": "audio/ogg", "m4a": "audio/mp4",
             "mp3": "audio/mpeg", "webp": "image/webp"}
    return known.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.part")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _sha_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest_bytes(manifest: dict) -> bytes:
    return json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")


def _rel(value: str) -> str | None:
    """A manifest path as a clean relative POSIX path, or None if it would leave the pack
    (absolute, ``..``, a drive)."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    p = PurePosixPath(value.replace("\\", "/"))
    if p.is_absolute() or any(part in ("..", "") for part in p.parts) or ":" in p.parts[0]:
        return None
    parts = [x for x in p.parts if x != "."]
    return "/".join(parts) or None


def media_ref(value) -> str | None:
    """The media file a manifest ``file``/``picture`` names (``media/<sha>.<ext>``)."""
    if not isinstance(value, str) or not value.startswith(MEDIA + "/"):
        return None
    name = value[len(MEDIA) + 1:]
    return name if _MEDIA_NAME.match(name) else None


def _the_set(manifest: dict) -> dict:
    return manifest["sets"][0]


def _media_fields(tile: dict) -> Iterable[str]:
    return (k for k in ("file", "picture") if isinstance(tile.get(k), str) and tile[k])


def referenced(manifest: dict) -> set[str]:
    out = set()
    for tile in _the_set(manifest).get("tiles", []):
        if isinstance(tile, dict):
            for k in _media_fields(tile):
                name = media_ref(tile[k])
                if name:
                    out.add(name)
    return out


class _Budget:
    """Bytes left to read out of one upload."""

    def __init__(self, limit: int):
        self.limit, self.left = limit, limit

    def take(self, n: int) -> None:
        self.left -= n
        if self.left < 0:
            raise TooLarge(f"The set file unpacks to more than {self.limit / 1048576:g} MB, "
                           "the most this server takes.")


class SetStore:
    """Every hosted set, in ``root`` (``state_dir/sets``)."""

    def __init__(self, root: Path, limits: Limits | None = None,
                 clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.limits = limits or Limits()
        self.clock = clock
        self._lock = threading.RLock()

    # --- paths and records ---------------------------------------------------------------

    def _tmp(self) -> Path:
        d = self.root / ".tmp"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def temp_file(self) -> Path:
        """A fresh file name on the store's file system, for an upload to land in."""
        return self._tmp() / f"up-{secrets.token_hex(8)}"

    def _dir(self, set_id: str) -> Path:
        if not isinstance(set_id, str) or not _ID.match(set_id):
            raise NotFound(f"No hosted set {set_id!r}.")
        d = self.root / set_id
        if not (d / META).is_file():
            raise NotFound(f"No hosted set {set_id!r}.")
        return d

    def _ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.name for p in self.root.iterdir()
                      if _ID.match(p.name) and (p / META).is_file())

    def _load(self, set_id: str) -> tuple[Path, dict, dict]:
        """(folder, meta, manifest). A manifest that doesn't match the meta's hash was
        written by a change that stopped before its meta: that change counts as a new
        revision, so a writer holding the old one is refused."""
        d = self._dir(set_id)
        meta = json.loads((d / META).read_text(encoding="utf-8"))
        raw = (d / MANIFEST).read_bytes()
        if meta.get("manifest_sha256") != _sha_of(raw):
            with self._lock:
                meta = json.loads((d / META).read_text(encoding="utf-8"))
                raw = (d / MANIFEST).read_bytes()
                if meta.get("manifest_sha256") != _sha_of(raw):
                    meta.update(revision=int(meta.get("revision", 0)) + 1,
                                manifest_sha256=_sha_of(raw), updated=iso(self.clock()))
                    _write_json(d / META, meta)
        return d, meta, json.loads(raw)

    def _summary(self, d: Path, meta: dict, manifest: dict) -> dict:
        the_set = _the_set(manifest)
        media = d / MEDIA
        size = sum(p.stat().st_size for p in media.iterdir()) if media.is_dir() else 0
        return {"id": meta["id"], "name": the_set.get("name", ""),
                "revision": meta["revision"], "created": meta["created"],
                "updated": meta["updated"], "tiles": len(the_set.get("tiles", [])),
                "bytes": size, "format": manifest.get("format"),
                "version": manifest.get("version"),
                "linked_sets": setlinks.linked_sets(the_set)}

    @staticmethod
    def _check(set_id: str, meta: dict, base: int | None) -> None:
        if base is not None and base != meta["revision"]:
            raise Conflict(set_id, meta["revision"], base)

    def _unique_name(self, name: str, exclude: str | None = None) -> str:
        taken = set()
        for sid in self._ids():
            if sid == exclude:
                continue
            try:
                taken.add(_the_set(self._load(sid)[2]).get("name", "").casefold())
            except (OSError, ValueError, KeyError, IndexError, SetError):
                continue
        if name.casefold() not in taken:
            return name
        n = 2
        while f"{name} {n}".casefold() in taken:
            n += 1
        return f"{name} {n}"

    def _write(self, d: Path, meta: dict, manifest: dict) -> None:
        """Write the manifest, then the meta naming it (see :meth:`_load`)."""
        raw = _manifest_bytes(manifest)
        tmp = d / f".{MANIFEST}.{secrets.token_hex(4)}.part"
        try:
            with open(tmp, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, d / MANIFEST)
        finally:
            tmp.unlink(missing_ok=True)
        meta["manifest_sha256"] = _sha_of(raw)
        _write_json(d / META, meta)

    def _prune_media(self, d: Path, manifest: dict) -> None:
        keep = referenced(manifest)
        media = d / MEDIA
        if media.is_dir():
            for p in media.iterdir():
                if p.name not in keep:
                    p.unlink(missing_ok=True)

    # --- reading --------------------------------------------------------------------------

    def list(self) -> list[dict]:
        out = []
        for sid in self._ids():
            try:
                out.append(self._summary(*self._load(sid)))
            except (OSError, ValueError, KeyError, IndexError):
                continue  # a broken folder is left alone, not listed
        out.sort(key=lambda s: (s["name"].casefold(), s["id"]))
        return out

    @staticmethod
    def list_etag(sets: list[dict]) -> str:
        key = json.dumps([[s["id"], s["revision"], s["name"]] for s in sets])
        return '"' + _sha_of(key.encode())[:32] + '"'

    @staticmethod
    def set_etag(summary: dict) -> str:
        """The set's revision and what changes without a new one: what its links to other
        sets are now, and the ids its tiles were given to be linked to (:meth:`tile_id`)."""
        tiles = _the_set(summary["manifest"]).get("tiles", [])
        ids = [t.get(setlinks.ID) if isinstance(t, dict) else None for t in tiles]
        extra = [summary["links"], ids if any(ids) else []]
        now = "-" + _sha_of(json.dumps(extra).encode())[:12] if any(extra) else ""
        return f'"{summary["id"]}-{summary["revision"]}{now}"'

    def summary(self, set_id: str) -> dict:
        return self._summary(*self._load(set_id))

    def get(self, set_id: str) -> dict:
        d, meta, manifest = self._load(set_id)
        media = sorted((p.name, p.stat().st_size) for p in (d / MEDIA).iterdir()) \
            if (d / MEDIA).is_dir() else []
        the_set = _the_set(manifest)
        others = self._existing(setlinks.linked_sets(the_set))
        return {**self._summary(d, meta, manifest), "manifest": manifest,
                "links": setlinks.describe(the_set, {
                    sid: _the_set(m) for sid, (_d, m) in others.items()}),
                "media": [{"name": n, "size": s} for n, s in media]}

    def _existing(self, ids: Iterable[str]) -> dict[str, tuple[Path, dict]]:
        """(folder, manifest) of those of ``ids`` that can be read, by id."""
        out = {}
        for sid in ids:
            try:
                d, _meta, manifest = self._load(sid)
                _the_set(manifest)
            except (OSError, ValueError, KeyError, IndexError, SetError):
                continue
            out[sid] = (d, manifest)
        return out

    def _with_linked(self, set_id: str) -> dict[str, tuple[Path, dict]]:
        """The set, then every set its actions reach into, and those sets' in turn."""
        d, _meta, manifest = self._load(set_id)
        found = {set_id: (d, manifest)}
        ahead = [manifest]
        while ahead:
            new = [s for s in setlinks.linked_sets(_the_set(ahead.pop(0))) if s not in found]
            for sid, (folder, other) in self._existing(new).items():
                found[sid] = (folder, other)
                ahead.append(other)
        return found

    def media_path(self, set_id: str, name: str) -> Path:
        """The file ``name`` names: ``<sha256>.<ext>``, or the bare hash."""
        d = self._dir(set_id)
        if _SHA.match(name or ""):
            found = sorted((d / MEDIA).glob(name + ".*")) if (d / MEDIA).is_dir() else []
            if found:
                return found[0]
        elif _MEDIA_NAME.match(name or "") and (d / MEDIA / name).is_file():
            return d / MEDIA / name
        raise NotFound(f"Set {set_id} has no media {name!r}.")

    def export(self, set_id: str, *, linked: bool = False) -> tuple[Path, str]:
        """Write the set as a ``.lsset`` file in the store's temp folder. Returns (the
        file, the name to download it as); the caller removes the file. ``linked`` puts the
        sets its actions reach into in the file too, after it, so those actions work where
        the file is opened. Everything about the file as a whole (its theme, its ``app``) is
        this set's."""
        if linked:
            found = self._with_linked(set_id)
        else:
            d, _meta, manifest = self._load(set_id)
            found = {set_id: (d, manifest)}
        d, manifest = found[set_id]
        sets = [_the_set(m) for _d, m in found.values()]
        setlinks.to_places(sets, list(found))
        # Before version 3 every hotkey was written, set by hand or not, and LeadStinger
        # tells them apart by the version: with one older set, the file is an older file.
        versions = [m["version"] for _d, m in found.values()
                    if isinstance(m.get("version"), int)]
        manifest = {**manifest, "sets": sets}
        if versions:
            manifest["version"] = min(versions)
        theme_folder = None
        taken: set[str] = set()
        if isinstance(manifest.get("theme_file"), str):
            rel = _rel(manifest["theme_file"])
            if rel and rel.startswith(THEME + "/") and (d / rel).exists():
                theme_folder = rel
                manifest["theme_file"] = PurePosixPath(rel).name
                taken.add(manifest["theme_file"].casefold())
        files: list[tuple[str, Path]] = []
        folders = []
        for (home, _m), the_set in zip(found.values(), sets):
            folder = _free_folder(safe_name(the_set.get("name") or "Set", fallback="Set"),
                                  taken)
            folders.append(folder)
            files += self._name_media(home, the_set, folder)
        folder = folders[0]
        out = self._tmp() / f"export-{secrets.token_hex(8)}{EXTENSION}"
        try:
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED,
                                 allowZip64=True) as zf:
                zf.writestr("manifest.json", _manifest_bytes(manifest),
                            compress_type=zipfile.ZIP_DEFLATED)
                if theme_folder:
                    base = d / theme_folder
                    target = PurePosixPath(theme_folder).name
                    if base.is_file():
                        zf.write(base, target)
                    else:
                        for p in sorted(base.rglob("*")):
                            if p.is_file():
                                zf.write(p, f"{target}/{p.relative_to(base).as_posix()}",
                                         compress_type=zipfile.ZIP_DEFLATED)
                for arcname, src in files:
                    raw = src.suffix.lstrip(".") in _RAW
                    zf.write(src, arcname, compress_type=zipfile.ZIP_DEFLATED if raw
                             else zipfile.ZIP_STORED)
        except BaseException:
            out.unlink(missing_ok=True)
            raise
        return out, folder + EXTENSION

    @staticmethod
    def _name_media(home: Path, the_set: dict, folder: str) -> list[tuple[str, Path]]:
        """Name the set's clips and pictures after their tiles, in ``folder`` of the file:
        (name in the file, the media file) of each. Changes the tiles to match."""
        files: list[tuple[str, Path]] = []
        placed: dict[str, str] = {}
        for i, tile in enumerate(the_set.get("tiles", [])):
            if not isinstance(tile, dict):
                continue
            for key in _media_fields(tile):
                name = media_ref(tile[key])
                if not name:
                    continue
                if name not in placed:
                    ext = name.rsplit(".", 1)[1]
                    sub = "pictures/" if key == "picture" else ""
                    title = safe_name(str(tile.get("title") or "Untitled"), fallback="Untitled")
                    placed[name] = f"{folder}/{sub}{i + 1:02d} {title}.{ext}"
                    files.append((placed[name], home / MEDIA / name))
                tile[key] = placed[name]
        return files

    # --- uploads (whole set files) ---------------------------------------------------------

    def upload(self, file: Path, *, name: str | None = None) -> dict:
        """Every set in the set file ``file`` becomes a new hosted set. ``name`` names it
        (a file with one set only). Returns ``{sets: [summary], warnings: [text]}``."""
        warnings: list[str] = []
        staged = self._stage(file, warnings)
        try:
            if name is not None:
                if len(staged) != 1:
                    raise SetError(f"name is for a file with one set; this one has "
                                   f"{len(staged)}")
                _the_set(staged[0][1])["name"] = check_name(name)
            out = []
            with self._lock:
                ids: list[str] = []
                while len(ids) < len(staged):
                    sid = self._new_id()
                    if sid not in ids:
                        ids.append(sid)
                self._link(staged, ids, warnings)
                for sid, (folder, manifest) in zip(ids, staged):
                    the_set = _the_set(manifest)
                    the_set["name"] = self._unique_name(_name_of(the_set))
                    now = iso(self.clock())
                    meta = {"id": sid, "revision": 1, "created": now, "updated": now}
                    self._write(folder, meta, manifest)
                    os.replace(folder, self.root / sid)
                    out.append(self.summary(sid))
            return {"sets": out, "warnings": warnings}
        finally:
            for folder, _ in staged:
                shutil.rmtree(folder, ignore_errors=True)

    def replace(self, set_id: str, file: Path, base_revision: int) -> dict:
        """Replace a set with the one set in ``file``. ``base_revision`` must be its
        revision now (:class:`Conflict` otherwise)."""
        self._check(set_id, self._load(set_id)[1], base_revision)  # fail before unpacking
        warnings: list[str] = []
        staged = self._stage(file, warnings)
        try:
            if len(staged) != 1:
                raise SetError(f"Replacing a set takes a file with one set; this one has "
                               f"{len(staged)}.")
            folder, manifest = staged[0]
            with self._lock:
                d, meta, old = self._load(set_id)
                self._check(set_id, meta, base_revision)
                self._link(staged, [set_id], warnings)
                the_set = _the_set(manifest)
                lost = set(setlinks.links(_the_set(old))) - set(setlinks.links(the_set))
                if lost:
                    warnings.append(f"The set's actions pointed at {len(lost)} thing(s) in "
                                    "other hosted sets that the new file doesn't name; those "
                                    "targets are gone.")
                setlinks.carry_ids(_the_set(old), the_set)
                the_set["name"] = self._unique_name(_name_of(the_set), exclude=set_id)
                meta = {**meta, "revision": meta["revision"] + 1,
                        "updated": iso(self.clock())}
                self._write(folder, meta, manifest)
                trash = self._tmp() / f"old-{set_id}-{secrets.token_hex(4)}"
                os.replace(d, trash)
                os.replace(folder, d)
            shutil.rmtree(trash, ignore_errors=True)
            return {"sets": [self.summary(set_id)], "warnings": warnings}
        finally:
            for f, _ in staged:  # gone already when it was swapped in
                shutil.rmtree(f, ignore_errors=True)

    def _link(self, staged: list[tuple[Path, dict]], ids: list[str],
              warnings: list[str]) -> None:
        """Point the action targets of one file's sets at the hosted sets they become."""
        sets = [_the_set(manifest) for _folder, manifest in staged]
        for the_set, dropped in zip(sets, setlinks.from_places(sets, ids)):
            name = _name_of(the_set)
            if dropped:
                warnings.append(f"Set {name!r}: {dropped} action target(s) name nothing in "
                                "the file and were dropped.")
            there = set(ids) | set(self._ids())
            gone = sum(sid not in there for sid, _tile in setlinks.links(the_set))
            if gone:
                warnings.append(f"Set {name!r}: {gone} action target(s) are in hosted sets "
                                "this server doesn't have; they are kept but do nothing.")

    def _new_id(self) -> str:
        while True:
            sid = secrets.token_hex(8)
            if not (self.root / sid).exists():
                return sid

    def _stage(self, file: Path, warnings: list[str]) -> list[tuple[Path, dict]]:
        """Read a set file into one staging folder per set: ``(folder, manifest)``."""
        lim = self.limits
        if file.stat().st_size > lim.max_bytes:
            raise TooLarge(f"The file is larger than {lim.max_bytes / 1048576:g} MB, the "
                           "most this server takes.")
        try:
            zf = zipfile.ZipFile(file)
        except (zipfile.BadZipFile, OSError):
            raise SetError("That isn't a set file: it isn't a zip file.") from None
        staged: list[tuple[Path, dict]] = []
        try:
            with zf:
                infos = zf.infolist()
                if len(infos) > lim.max_entries:
                    raise SetError(f"The file holds {len(infos)} files; at most "
                                   f"{lim.max_entries} are allowed.")
                names: dict[str, zipfile.ZipInfo] = {}
                for info in infos:
                    rel = _rel(info.filename)
                    if rel is None or info.is_dir():
                        continue
                    parts = rel.split("/")
                    if any(p in _JUNK or p.startswith("._") for p in parts):
                        continue
                    names.setdefault(rel, info)
                root = self._pack_root(names)
                manifest = self._read_manifest(zf, names[root + MANIFEST])
                budget = _Budget(lim.max_bytes)
                for index, the_set in enumerate(manifest["sets"]):
                    folder = self._tmp() / f"stage-{secrets.token_hex(8)}"
                    (folder / MEDIA).mkdir(parents=True)
                    staged.append((folder, None))  # cleaned up on failure
                    hosted = self._hosted_manifest(manifest, index)
                    try:
                        self._stage_files(zf, names, root, hosted, folder, budget)
                    except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
                        raise SetError(f"The set file is damaged: {exc}") from None
                    except (NotImplementedError, RuntimeError) as exc:  # e.g. encrypted
                        raise SetError(f"Can't read the set file: {exc}") from None
                    staged[-1] = (folder, hosted)
        except BaseException:
            for folder, _ in staged:
                shutil.rmtree(folder, ignore_errors=True)
            raise
        return staged

    @staticmethod
    def _pack_root(names: dict[str, zipfile.ZipInfo]) -> str:
        if MANIFEST in names:
            return ""
        tops = {n.split("/", 1)[0] for n in names if "/" in n}
        loose = [n for n in names if "/" not in n]
        if len(tops) == 1 and not loose:
            top = tops.pop()
            if f"{top}/{MANIFEST}" in names:
                return top + "/"
        raise SetError("That isn't a set file: it has no manifest.json at its top.")

    def _read_manifest(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> dict:
        lim = self.limits.max_manifest_bytes
        with zf.open(info) as fh:
            raw = fh.read(lim + 1)
        if len(raw) > lim:
            raise TooLarge(f"manifest.json is larger than {lim >> 20} MB.")
        try:
            manifest = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise SetError(f"manifest.json isn't valid JSON: {exc}") from None
        if not isinstance(manifest, dict):
            raise SetError("manifest.json must be a JSON object.")
        fmt = manifest.get("format")
        if fmt not in (None, FORMAT, STARTER_FORMAT):
            raise SetError(f"manifest.json's format {fmt!r} isn't a LeadStinger set.")
        sets = manifest.get("sets")
        if not isinstance(sets, list) or not sets or not all(isinstance(s, dict) for s in sets):
            raise SetError("manifest.json has no sets.")
        if len(sets) > self.limits.max_sets:
            raise SetError(f"The file holds {len(sets)} sets; at most "
                           f"{self.limits.max_sets} are allowed.")
        for s in sets:
            if not isinstance(s.get("tiles", []), list):
                raise SetError(f"Set {s.get('name')!r}: tiles must be a list.")
            if len(s.get("tiles", [])) > self.limits.max_tiles:
                raise SetError(f"Set {s.get('name')!r} has more than "
                               f"{self.limits.max_tiles} tiles.")
        return manifest

    @staticmethod
    def _hosted_manifest(manifest: dict, index: int) -> dict:
        """The manifest of one hosted set: the file's own fields, its one set. A
        LeadStinger starter pack's manifest says the same in version 3 of a set file; an
        older set file keeps its version (LeadStinger reads its hotkeys by it). Its action
        targets still name places in the file (:meth:`_link`)."""
        hosted = json.loads(json.dumps({k: v for k, v in manifest.items() if k != "sets"}))
        if manifest.get("format") in (None, STARTER_FORMAT):
            hosted["format"], hosted["version"] = FORMAT, VERSION
        elif not isinstance(manifest.get("version"), int):
            hosted["version"] = VERSION
        hosted["sets"] = [json.loads(json.dumps(manifest["sets"][index]))]
        return hosted

    def _stage_files(self, zf: zipfile.ZipFile, names: dict[str, zipfile.ZipInfo],
                     root: str, hosted: dict, folder: Path, budget: _Budget) -> None:
        the_set = _the_set(hosted)
        set_name = the_set.get("name")
        done: dict[str, str] = {}
        for i, tile in enumerate(the_set.get("tiles", [])):
            if not isinstance(tile, dict):
                raise SetError(f"Set {set_name!r}, tile {i + 1}: must be a JSON object.")
            for key in _media_fields(tile):
                rel = _rel(tile[key])
                info = names.get(root + rel) if rel else None
                if info is None:
                    raise SetError(f"Set {set_name!r}, tile {i + 1}: its {key} "
                                   f"{tile[key]!r} isn't in the file.")
                if rel not in done:
                    done[rel] = self._extract_media(zf, info, rel, folder, budget)
                tile[key] = f"{MEDIA}/{done[rel]}"
        theme = hosted.get("theme_file")
        if isinstance(theme, str) and theme:
            rel = _rel(theme)
            if rel is None:
                raise SetError(f"theme_file {theme!r} is outside the file.")
            hosted["theme_file"] = self._extract_theme(zf, names, root, rel, folder, budget)

    def _extract_media(self, zf, info, rel: str, folder: Path, budget: _Budget) -> str:
        if info.file_size > budget.left:
            budget.take(info.file_size)  # its header says so already: don't read it
        ext = check_ext_or_bin(PurePosixPath(rel).suffix)
        tmp = folder / f".part-{secrets.token_hex(4)}"
        h = hashlib.sha256()
        with zf.open(info) as src, open(tmp, "wb") as out:
            while chunk := src.read(_CHUNK):
                budget.take(len(chunk))  # what is really read, not what the header says
                h.update(chunk)
                out.write(chunk)
        name = f"{h.hexdigest()}.{ext}"
        os.replace(tmp, folder / MEDIA / name)
        return name

    def _extract_theme(self, zf, names, root: str, rel: str, folder: Path,
                       budget: _Budget) -> str:
        base = PurePosixPath(rel).name
        target = folder / THEME / base
        inside = [(n, i) for n, i in names.items() if n.startswith(root + rel + "/")]
        if root + rel in names:
            inside = [(root + rel, names[root + rel])]
        if not inside:
            raise SetError(f"theme_file {rel!r} isn't in the file.")
        for n, info in inside:
            sub = n[len(root + rel):].lstrip("/")
            dest = target / sub if sub else target
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(dest, "wb") as out:
                while chunk := src.read(_CHUNK):
                    budget.take(len(chunk))
                    out.write(chunk)
        return f"{THEME}/{base}"

    # --- edits ------------------------------------------------------------------------------

    def put_manifest(self, set_id: str, raw: bytes, base_revision: int) -> dict:
        """Replace the manifest. It must name only media the set has (add new ones first,
        :meth:`add_media`); media it no longer names are removed."""
        if len(raw) > self.limits.max_manifest_bytes:
            raise TooLarge(f"The manifest is larger than "
                           f"{self.limits.max_manifest_bytes >> 20} MB.")
        try:
            manifest = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise SetError(f"The manifest isn't valid JSON: {exc}") from None
        with self._lock:
            d, meta, old = self._load(set_id)
            self._check(set_id, meta, base_revision)
            self._validate(d, manifest)
            the_set = _the_set(manifest)
            setlinks.carry_ids(_the_set(old), the_set)
            the_set["name"] = self._unique_name(check_name(the_set.get("name")),
                                                exclude=set_id)
            meta = {**meta, "revision": meta["revision"] + 1, "updated": iso(self.clock())}
            self._write(d, meta, manifest)
            self._prune_media(d, manifest)
            return self.summary(set_id)

    def _validate(self, d: Path, manifest) -> None:
        if not isinstance(manifest, dict):
            raise SetError("The manifest must be a JSON object.")
        fmt = manifest.get("format")
        if fmt is not None and fmt != FORMAT:
            raise SetError(f"format must be {FORMAT!r}.")
        manifest.setdefault("format", FORMAT)
        if not isinstance(manifest.setdefault("version", VERSION), int):
            raise SetError("version must be a whole number.")
        sets = manifest.get("sets")
        if not isinstance(sets, list) or len(sets) != 1 or not isinstance(sets[0], dict):
            raise SetError("A hosted set's manifest holds exactly one set in sets.")
        tiles = sets[0].setdefault("tiles", [])
        if not isinstance(tiles, list):
            raise SetError("tiles must be a list.")
        if len(tiles) > self.limits.max_tiles:
            raise SetError(f"A set holds at most {self.limits.max_tiles} tiles.")
        for i, tile in enumerate(tiles):
            if not isinstance(tile, dict):
                raise SetError(f"Tile {i + 1} must be a JSON object.")
            for key in ("file", "picture"):
                value = tile.get(key)
                if value in (None, ""):
                    continue
                name = media_ref(value)
                if name is None:
                    raise SetError(f"Tile {i + 1}: {key} must name media/<sha256>.<ext>, "
                                   f"not {value!r}.")
                if not (d / MEDIA / name).is_file():
                    raise SetError(f"Tile {i + 1}: the set has no {value!r}; upload it first.")
        theme = manifest.get("theme_file")
        if theme is not None:
            rel = _rel(theme) if isinstance(theme, str) else None
            if not rel or not rel.startswith(THEME + "/") or not (d / rel).exists():
                raise SetError(f"theme_file must name the set's own theme ({theme!r} isn't).")

    def _take_media(self, d: Path, src: Path, ext: str | None) -> tuple[str, int]:
        """Move the uploaded file ``src`` into the set's media; (its name, its size)."""
        with open(src, "rb") as fh:
            head = fh.read(16)
            if not head:
                raise SetError("The request has no file in it: send it as the body.")
            h = hashlib.sha256(head)
            while chunk := fh.read(_CHUNK):
                h.update(chunk)
        ext = ext or sniff_ext(head)
        if ext is None:
            raise Unsupported("Can't tell what kind of file this is: pass ext (e.g. flac).")
        name = f"{h.hexdigest()}.{ext}"
        (d / MEDIA).mkdir(exist_ok=True)
        size = src.stat().st_size
        if (d / MEDIA / name).is_file():
            src.unlink(missing_ok=True)
        else:
            os.replace(src, d / MEDIA / name)
        return name, size

    def add_media(self, set_id: str, src: Path, ext: str | None = None) -> dict:
        """Add one file to the set's media, for a manifest to name next. The revision
        doesn't change; the next manifest write removes it unless it names it."""
        with self._lock:
            d = self._dir(set_id)
            name, size = self._take_media(d, src, check_ext(ext))
            return {"media": name, "file": f"{MEDIA}/{name}", "size": size,
                    "sha256": name.split(".", 1)[0]}

    def add_tile(self, set_id: str, src: Path, *, title: str | None = None,
                 ext: str | None = None, base_revision: int | None = None) -> dict:
        """Append a tile playing the uploaded file."""
        with self._lock:
            d, meta, manifest = self._load(set_id)
            self._check(set_id, meta, base_revision)
            tiles = _the_set(manifest).setdefault("tiles", [])
            if len(tiles) >= self.limits.max_tiles:
                raise SetError(f"A set holds at most {self.limits.max_tiles} tiles.")
            name, _size = self._take_media(d, src, check_ext(ext))
            tile = {"file": f"{MEDIA}/{name}"}
            if title is not None and title.strip():
                tile["title"] = title.strip()[:200]
            tiles.append(tile)
            meta = {**meta, "revision": meta["revision"] + 1, "updated": iso(self.clock())}
            self._write(d, meta, manifest)
            return {**self.summary(set_id), "tile": len(tiles) - 1, "file": tile["file"]}

    def replace_tile_file(self, set_id: str, index: int, src: Path, *,
                          ext: str | None = None, base_revision: int | None = None) -> dict:
        """Give tile ``index`` (from 0) a new clip; every other field of it stays."""
        with self._lock:
            d, meta, manifest = self._load(set_id)
            self._check(set_id, meta, base_revision)
            tiles = _the_set(manifest).get("tiles", [])
            if not 0 <= index < len(tiles) or not isinstance(tiles[index], dict):
                raise NotFound(f"Set {set_id} has no tile {index}.")
            name, _size = self._take_media(d, src, check_ext(ext))
            tiles[index]["file"] = f"{MEDIA}/{name}"
            meta = {**meta, "revision": meta["revision"] + 1, "updated": iso(self.clock())}
            self._write(d, meta, manifest)
            self._prune_media(d, manifest)
            return {**self.summary(set_id), "tile": index, "file": tiles[index]["file"]}

    def tile_id(self, set_id: str, index: int, base_revision: int | None = None) -> dict:
        """The ``hosted_id`` of tile ``index`` (from 0), for a target in another set to link
        to; given one now if it has none. The revision doesn't change: the id is nothing a
        person set, and no open editor or LeadStinger should be refused over it. A write from
        a copy read before gets it back (:func:`setlinks.carry_ids`)."""
        with self._lock:
            d, meta, manifest = self._load(set_id)
            self._check(set_id, meta, base_revision)
            tiles = _the_set(manifest).get("tiles", [])
            if not 0 <= index < len(tiles) or not isinstance(tiles[index], dict):
                raise NotFound(f"Set {set_id} has no tile {index}.")
            before = tiles[index].get(setlinks.ID)
            own = setlinks.tile_id(tiles, index)
            if own != before:
                self._write(d, meta, manifest)
            return {"id": set_id, "revision": meta["revision"], "tile": index,
                    setlinks.ID: own}

    def rename(self, set_id: str, name: str, base_revision: int | None = None) -> dict:
        name = check_name(name)
        with self._lock:
            d, meta, manifest = self._load(set_id)
            self._check(set_id, meta, base_revision)
            _the_set(manifest)["name"] = self._unique_name(name, exclude=set_id)
            meta = {**meta, "revision": meta["revision"] + 1, "updated": iso(self.clock())}
            self._write(d, meta, manifest)
            return self.summary(set_id)

    def create(self, name: str | None = None, columns: int = 5) -> dict:
        """A new, empty set at revision 1 (named ``Set`` by default; a taken name gets a
        number), ``columns`` pads to a row, for an editor to fill."""
        if not isinstance(columns, int) or not 1 <= columns <= 12:
            raise SetError("columns must be a whole number from 1 to 12.")
        wanted = check_name(name) if name is not None else "Set"
        manifest = {"format": FORMAT, "version": VERSION, "app": "QuipClipper",
                    "sets": [{"name": wanted, "columns": columns, "tiles": []}]}
        with self._lock:
            folder = self._tmp() / f"stage-{secrets.token_hex(8)}"
            try:
                (folder / MEDIA).mkdir(parents=True)
                _the_set(manifest)["name"] = self._unique_name(wanted)
                sid = self._new_id()
                now = iso(self.clock())
                self._write(folder, {"id": sid, "revision": 1, "created": now,
                                     "updated": now}, manifest)
                os.replace(folder, self.root / sid)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            return self.summary(sid)

    def duplicate(self, set_id: str, name: str | None = None) -> dict:
        """A copy of the set, a new set at revision 1 (named ``<name> 2`` by default)."""
        with self._lock:
            d, _meta, manifest = self._load(set_id)
            wanted = check_name(name) if name is not None else _the_set(manifest).get("name")
            folder = self._tmp() / f"stage-{secrets.token_hex(8)}"
            try:
                shutil.copytree(d, folder, copy_function=_link_or_copy)
                manifest = json.loads(_manifest_bytes(manifest))
                _the_set(manifest)["name"] = self._unique_name(wanted or "Set")
                sid = self._new_id()
                now = iso(self.clock())
                self._write(folder, {"id": sid, "revision": 1, "created": now,
                                     "updated": now}, manifest)
                os.replace(folder, self.root / sid)
            finally:
                shutil.rmtree(folder, ignore_errors=True)
            return self.summary(sid)

    def delete(self, set_id: str, base_revision: int | None = None) -> dict:
        with self._lock:
            d, meta, manifest = self._load(set_id)
            self._check(set_id, meta, base_revision)
            trash = self._tmp() / f"old-{set_id}-{secrets.token_hex(4)}"
            os.replace(d, trash)
        shutil.rmtree(trash, ignore_errors=True)
        return {"deleted": set_id, "name": _the_set(manifest).get("name", "")}


def _name_of(the_set: dict) -> str:
    """An uploaded set's name, made one this store takes (LeadStinger's may be longer)."""
    raw = the_set.get("name")
    raw = raw.strip()[:80] if isinstance(raw, str) else ""
    return check_name(raw) if raw else "Set"


def _free_folder(name: str, taken: set[str]) -> str:
    """``name``, numbered if ``taken`` (compared without case) has it; added to it."""
    folder, n = name, 2
    while folder.casefold() in taken:
        folder, n = f"{name} {n}", n + 1
    taken.add(folder.casefold())
    return folder


def check_ext_or_bin(suffix: str) -> str:
    ext = suffix.lower().lstrip(".")
    return ext if _EXT.match(ext) else "bin"


def _link_or_copy(src, dst):
    """Media never change in place (a new clip is a new file), so a copy may share them."""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)
    return dst
