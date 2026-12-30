"""Async clip-job system.

Clip operations (re-encodes, gifs, channel splits, remux-first) can take real
time, so they run in a background thread pool.  ``POST /api/clip`` enqueues a
job and returns an id; ``GET /api/jobs/{id}`` polls for status; finished jobs
expose a download path.

The registry lives in memory — restarting the server clears it.  For a
single-server, single-user appliance this is fine; transcriptions, which can run for hours,
are also recorded on disk and queued again at the next start (:mod:`.stt_requests`).
"""

from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable


class Status(str, Enum):
    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


@dataclass
class Job:
    id: str
    status: Status = Status.queued
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    result_paths: list[Path] = field(default_factory=list)
    error: str | None = None
    # For the frontend: a human label summarising the request.
    label: str = ""
    # A long job (e.g. folder subtitle backfill) can publish a progress string
    # ("12/263 …") and honour a cooperative cancel by checking cancel_requested.
    progress: str | None = None
    # A job that knows how far it is in numbers (a transcription: seconds of audio heard of
    # how many) says so in these too, through :meth:`report`; ``progress_left`` is its
    # estimate of the seconds still to go, once it has enough to go on. ``progress_files``
    # is ``[i, n]`` for a job over several files (a folder transcription): the numbers
    # above are then the i-th file's.
    progress_done: float | None = None
    progress_total: float | None = None
    progress_left: float | None = None
    progress_files: list[int] | None = None
    # Where the estimate is measured from: (wall time, done) at this total's first report.
    _rate_from: tuple[float, float] | None = field(default=None, repr=False)
    cancel_requested: bool = False
    # Whether the job polls cancel_requested at all: one that doesn't (a clip cut)
    # runs to the end, so asking it to stop would only mislabel its result.
    cancellable: bool = False
    # Anything else a finished job hands back, as JSON (e.g. the leadstinger:// link
    # of a Send to LeadStinger job).
    result: dict[str, Any] | None = None
    # The paired app (client id) that started it, when one did: a scoped app's token sees
    # and cancels only its own jobs (POST /api/transcribe).
    owner: str | None = None
    # Runs exactly once when the job is over, however it ends: done, failed, cancelled
    # before it started, or dropped at shutdown (an upload's temporary files).
    cleanup: Callable[[], None] | None = field(default=None, repr=False)
    _cleaned: bool = field(default=False, repr=False)
    # Runs when someone cancels the job, or dismisses it once it's over; never at shutdown,
    # whose stop is not a person's.
    on_cancel: Callable[[], None] | None = field(default=None, repr=False)

    # The estimate waits for this much work and wall time since its baseline, so the first
    # chunk's start-up (loading a model, decoding) doesn't swing it wildly.
    ETA_MIN_WALL = 20.0

    def report(self, done: float, total: float, *, now: float | None = None) -> None:
        """Set the numeric progress (and the time-left estimate, from the pace since this
        total was first reported: a new total, such as the next file of a folder, starts
        the estimate afresh)."""
        now = time.time() if now is None else now
        if self._rate_from is None or self.progress_total != total or done < self._rate_from[1]:
            self._rate_from = (now, done)
            self.progress_left = None
        self.progress_done, self.progress_total = done, total
        t0, d0 = self._rate_from
        wall, work = now - t0, done - d0
        if work > 0 and wall >= self.ETA_MIN_WALL:
            self.progress_left = round(max(total - done, 0.0) * wall / work, 1)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "status": self.status.value,
            "label": self.label,
            "created": self.created,
        }
        if self.progress is not None:
            d["progress"] = self.progress
        if self.progress_total is not None:
            d["progress_done"] = round(self.progress_done or 0.0, 1)
            d["progress_total"] = round(self.progress_total, 1)
            if self.progress_left is not None and self.status == Status.running:
                d["progress_left"] = self.progress_left
        if self.progress_files is not None:
            d["progress_files"] = list(self.progress_files)
        if self.started is not None:
            d["started"] = self.started
        if self.finished is not None:
            d["finished"] = self.finished
            d["elapsed"] = round(self.finished - (self.started or self.created), 2)
        if self.result_paths:
            d["files"] = [
                {"name": p.name, "size": p.stat().st_size if p.exists() else 0}
                for p in self.result_paths
            ]
        if self.result is not None:
            d["result"] = self.result
        if self.error:
            d["error"] = self.error
        return d


def listing(jobs: Iterable[Job], limit: int = 20, *, active_only: bool = False) -> list[Job]:
    """The jobs to show: every queued or running one however old (newest first), then,
    unless ``active_only``, the ``limit`` that ended last. The limit never hides work in
    progress, and a long job that has just ended isn't pushed off by shorter, newer ones."""
    active, ended = [], []
    for job in jobs:
        # One read of one field decides, so a job that ends meanwhile lands in one list.
        end = job.finished
        if end is None:
            active.append(job)
        else:
            ended.append((end, job))
    active.sort(key=lambda j: j.created, reverse=True)
    if active_only:
        return active
    ended.sort(key=lambda e: e[0], reverse=True)
    return active + [job for _, job in ended[:limit]]


class JobRegistry:
    """Thread-safe job queue backed by a bounded thread pool."""

    # Finished jobs older than this are pruned on the next submit, so the
    # registry doesn't grow unboundedly on a long-running server.
    MAX_FINISHED_AGE = 24 * 3600

    def __init__(self, max_workers: int = 2,
                 on_done: Callable[[Job], None] | None = None) -> None:
        self._pool = ThreadPoolExecutor(max_workers=max_workers)
        # Called (on the worker thread) after each job that finishes as done.
        self._on_done = on_done
        self._jobs: dict[str, Job] = {}
        self._futures: dict[str, Future] = {}
        self._lock = threading.Lock()

    def submit(self, fn: Callable[[Job], list[Path]], *, label: str = "",
               cancellable: bool = False, cleanup: Callable[[], None] | None = None,
               owner: str | None = None,
               on_cancel: Callable[[], None] | None = None) -> Job:
        """Queue ``fn``. ``cleanup`` runs once when the job is over, however it ends
        (see :attr:`Job.cleanup`); ``on_cancel`` when someone cancels or dismisses it."""
        job = Job(id=uuid.uuid4().hex[:12], label=label, cancellable=cancellable,
                  cleanup=cleanup, owner=owner, on_cancel=on_cancel)
        cutoff = time.time() - self.MAX_FINISHED_AGE
        with self._lock:
            for jid, j in list(self._jobs.items()):
                if j.finished is not None and j.finished < cutoff:
                    del self._jobs[jid]
                    self._futures.pop(jid, None)
            self._jobs[job.id] = job
            self._futures[job.id] = self._pool.submit(self._run, job, fn)
        return job

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        """Cancel a job. Returns True if the job existed and was cancelled/pruned.

        A queued job that hasn't started is pulled from the pool and marked
        cancelled. A job that's already finished (done/failed/cancelled) is simply
        pruned from the registry. A *running* job can't be interrupted from here
        (its ffmpeg subprocess has its own timeout), so this returns False for it —
        the caller surfaces that as "can't cancel a running job".
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.status in (Status.done, Status.failed, Status.cancelled):
                del self._jobs[job_id]
                self._futures.pop(job_id, None)
                self._cancelled(job)
                return True
            if job.status == Status.running:
                return False  # in flight; the subprocess timeout will free it
            # Queued: try to yank the future from the pool before it starts.
            fut = self._futures.get(job_id)
            if fut is not None and fut.cancel():
                job.status = Status.cancelled
                job.finished = time.time()
                self._futures.pop(job_id, None)
                cancelled = True
            else:
                cancelled = False
        if cancelled:
            self._cancelled(job)
            self._clean(job)
            return True
        return False  # the worker grabbed it between our checks: treat it as running

    def all(self) -> list[Job]:
        """Every job it holds, in the order they were submitted."""
        with self._lock:
            return list(self._jobs.values())

    def shutdown(self, *, cancel: bool = False) -> None:
        """Stop taking jobs. With ``cancel``, queued jobs are dropped and running ones are
        asked to stop (cancellable ones poll for it), so exit doesn't wait them out."""
        if cancel:
            with self._lock:
                for job in self._jobs.values():
                    if job.cancellable and job.status in (Status.queued, Status.running):
                        job.cancel_requested = True
        self._pool.shutdown(wait=False, cancel_futures=cancel)
        if cancel:  # a queued job the pool dropped never runs: clean up after it here
            with self._lock:
                dropped = [self._jobs[j] for j, f in self._futures.items()
                           if f.cancelled() and j in self._jobs]
            for job in dropped:
                self._clean(job)

    @staticmethod
    def _cancelled(job: Job) -> None:
        """Run the job's ``on_cancel``: a person ended it."""
        if job.on_cancel is not None:
            try:
                job.on_cancel()
            except Exception:
                pass  # never fails the cancel

    @staticmethod
    def _clean(job: Job) -> None:
        """Run the job's cleanup, once."""
        if job.cleanup is None or job._cleaned:
            return
        job._cleaned = True
        try:
            job.cleanup()
        except Exception:
            pass  # cleanup never fails a job

    def request_cancel(self, job_id: str) -> bool:
        """Ask a running job to stop at its next checkpoint (cooperative — the
        job function must poll ``job.cancel_requested``). Returns True if the job
        exists and can stop; False for one that can't (it runs to the end: 409).
        A queued/finished job is handled by :meth:`cancel` instead."""
        job = self._jobs.get(job_id)
        if job is None or not job.cancellable:
            return False
        job.cancel_requested = True
        self._cancelled(job)
        return True

    def _run(self, job: Job, fn: Callable[[Job], list[Path]]) -> None:
        if job.status == Status.cancelled:  # cancelled after submit, before start
            self._clean(job)
            return
        job.status = Status.running
        job.started = time.time()
        try:
            job.result_paths = fn(job)
            job.status = Status.cancelled if job.cancel_requested else Status.done
        except Exception as exc:
            job.error = str(exc)
            job.status = Status.failed
        finally:
            job.finished = time.time()
            self._clean(job)
        if job.status == Status.done and self._on_done is not None:
            try:
                self._on_done(job)
            except Exception:
                pass  # a follow-up (e.g. a Jellyfin library scan) never fails the job
