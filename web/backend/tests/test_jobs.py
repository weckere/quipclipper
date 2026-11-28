"""JobRegistry: shutting down with cancel (M21 release review, BE-3); numeric progress."""

from __future__ import annotations

import threading
import time

from quipclipper_web.jobs import Job, JobRegistry, Status


def test_shutdown_with_cancel_stops_the_running_job_and_drops_the_queue():
    reg = JobRegistry(max_workers=1)
    started = threading.Event()
    ran = []

    def slow(job):
        started.set()
        deadline = time.monotonic() + 10
        while not job.cancel_requested and time.monotonic() < deadline:
            time.sleep(0.01)
        return []

    running = reg.submit(slow, cancellable=True)
    queued = reg.submit(lambda job: ran.append(job.id) or [], cancellable=True)
    assert started.wait(5)
    reg.shutdown(cancel=True)
    deadline = time.monotonic() + 5
    while running.finished is None:
        assert time.monotonic() < deadline, "the running job never stopped"
        time.sleep(0.01)
    assert running.status.value == "cancelled"
    time.sleep(0.1)
    assert ran == [] and queued.status.value == "queued"


def test_report_gives_numbers_and_a_time_left_once_it_has_enough_to_go_on():
    job = Job(id="j", status=Status.running)
    job.report(0, 3600, now=1000.0)
    assert job.to_dict()["progress_done"] == 0 and job.to_dict()["progress_total"] == 3600
    job.report(180, 3600, now=1010.0)  # 10 s in: too soon to say
    assert "progress_left" not in job.to_dict()
    job.report(360, 3600, now=1060.0)  # 360 s heard in 60 s: 3240 s to go at 6x
    assert job.to_dict()["progress_left"] == 540.0
    # A new total (the next file of a folder) starts the estimate afresh.
    job.progress_files = [2, 3]
    job.report(0, 600, now=1100.0)
    d = job.to_dict()
    assert "progress_left" not in d and d["progress_total"] == 600 and d["progress_files"] == [2, 3]
    job.status = Status.done
    job.report(600, 600, now=1200.0)
    assert "progress_left" not in job.to_dict()


def test_a_job_without_numbers_says_none():
    d = Job(id="k").to_dict()
    assert not {"progress_done", "progress_total", "progress_left", "progress_files"} & d.keys()
