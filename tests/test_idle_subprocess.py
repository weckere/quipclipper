"""at_idle_priority (M20 library index): every ffprobe/ffmpeg a thread starts inside it
runs through quipclipper.idle, and a cancel kills the one in flight."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from quipclipper import idle, subtitles, transcribe
from quipclipper.subtitles import Cancelled, at_idle_priority, list_embedded_tracks

PATIENCE = 600  # seconds before a wait gives up on a hang; no test's outcome depends on it

# Records its pid and the priority it runs at, then answers like `ffprobe -of json` with no
# streams, or with FAKE_PROBE_HANG never does.
FAKE_PROBE = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    rec = {{"pid": os.getpid(), "nice": os.nice(0),
           "idle": os.environ.get("QC_TEST_IDLE")}}
    with open(os.environ["FAKE_PROBE_OUT"], "a") as f:
        f.write(json.dumps(rec) + "\\n")
    if os.environ.get("FAKE_PROBE_HANG"):
        time.sleep(3600)
    print(json.dumps({{"streams": []}}))
''')


@pytest.fixture
def fake_probe(tmp_path: Path, monkeypatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    probe = bin_dir / "ffprobe"
    probe.write_text(FAKE_PROBE.format(python=sys.executable))
    probe.chmod(probe.stat().st_mode | stat.S_IXUSR)
    out = tmp_path / "probes.jsonl"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_PROBE_OUT", str(out))
    monkeypatch.setattr(subtitles, "_PROBE_TIMEOUT", PATIENCE)
    return out


def _records(out: Path) -> list[dict]:
    import json
    return [json.loads(line) for line in out.read_text().splitlines()]


def test_outside_the_context_a_probe_runs_at_normal_priority(fake_probe, tmp_path):
    video = tmp_path / "film.mkv"
    video.write_bytes(b"")
    assert list_embedded_tracks(video) == []
    rec = _records(fake_probe)[0]
    assert rec["nice"] == os.nice(0) and not rec["idle"]  # not through the launcher at all


def _is_idle(pid: int) -> bool:
    """Whether process ``pid`` runs at idle priority, read from outside: once it does, it may
    not get the CPU to say so for minutes. (macOS shows its background policy only to the
    process itself: test_lower_priority_takes_every_step.)"""
    if os.getpriority(os.PRIO_PROCESS, pid) != 19:
        return False
    return not hasattr(os, "SCHED_IDLE") or os.sched_getscheduler(pid) == os.SCHED_IDLE


class Look:
    """A ``cancelled`` check that stops the child (a fake probe that hangs) as soon as it is
    seen at idle priority, or is running without being there. So nothing waits for an idle
    process to get anything done."""

    def __init__(self, monkeypatch, out: Path) -> None:
        self.idle = False
        self.out = out
        self.children = started = []
        monkeypatch.setenv("FAKE_PROBE_HANG", "1")

        class Popen(subprocess.Popen):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                started.append(self)

        monkeypatch.setattr(subprocess, "Popen", Popen)

    def __call__(self) -> bool:
        running = self.out.exists()  # asked first: the launcher lowers, then runs it
        self.idle = _is_idle(self.children[0].pid)
        return self.idle or running


@pytest.mark.real_idle
def test_inside_the_context_a_probe_runs_at_idle_priority(fake_probe, tmp_path, monkeypatch):
    video = tmp_path / "film.mkv"
    video.write_bytes(b"")
    look = Look(monkeypatch, fake_probe)
    with pytest.raises(Cancelled), at_idle_priority(look):
        list_embedded_tracks(video)
    assert look.idle


@pytest.mark.real_idle
def test_transcription_runs_its_commands_at_idle_priority(fake_probe, monkeypatch):
    look = Look(monkeypatch, fake_probe)
    with pytest.raises(transcribe.Cancelled):
        transcribe._run(["ffprobe"], cancelled=look, timeout=PATIENCE)
    assert look.idle
    assert look.children[0].args == [sys.executable, "-m", "quipclipper.idle", "ffprobe"]


def test_lower_priority_takes_every_step(monkeypatch):
    # Recorded, not done: a process can't raise its priority again.
    asked = []
    monkeypatch.setattr(os, "nice", lambda by: asked.append(("nice", by)) or 0)
    monkeypatch.setattr(idle, "_ioprio_idle", lambda: asked.append("io") or True)
    want, done = [("nice", 0), ("nice", 19)], ["nice19"]
    if hasattr(os, "SCHED_IDLE"):
        monkeypatch.setattr(os, "sched_setscheduler", lambda *a: asked.append(a[:2]))
        want.append((0, os.SCHED_IDLE))
        done.append("sched_idle")
    if hasattr(os, "PRIO_DARWIN_BG"):
        monkeypatch.setattr(os, "setpriority", lambda *a: asked.append(a))
        want.append((os.PRIO_DARWIN_PROCESS, 0, os.PRIO_DARWIN_BG))
        done.append("darwin_bg")
    assert idle.lower_priority() == [*done, "io_idle"]
    assert asked == [*want, "io"]


def test_children_of_other_tests_run_at_normal_priority(fake_probe, tmp_path):
    """conftest.py: only the tests marked real_idle depend on what an idle child gets."""
    video = tmp_path / "film.mkv"
    video.write_bytes(b"")
    with at_idle_priority():
        assert list_embedded_tracks(video) == []
    rec = _records(fake_probe)[0]
    assert rec["idle"] and rec["nice"] == os.nice(0)


@pytest.mark.real_idle
def test_the_idle_wrapper_carries_the_command(monkeypatch, tmp_path):
    seen = {}

    class Proc:
        returncode = 0

        def __init__(self, argv, **kw):
            seen["argv"], seen["kw"] = argv, kw

        def communicate(self, timeout=None):
            return '{"streams": []}', ""

        def poll(self):
            return 0

    monkeypatch.setattr(subtitles.shutil, "which", lambda _: "/usr/bin/ffprobe")
    monkeypatch.setattr(subtitles.subprocess, "Popen", Proc)
    with at_idle_priority():
        list_embedded_tracks(tmp_path / "film.mkv")
    assert seen["argv"][:3] == idle.wrap([])[:3] == [sys.executable, "-m", "quipclipper.idle"]
    assert seen["argv"][3] == "ffprobe"
    assert seen["kw"]["env"]["PYTHONPATH"]  # the bare interpreter finds quipclipper.idle


def test_the_context_is_per_thread(fake_probe, tmp_path):
    """Another thread (a search request) keeps running its probes at normal priority."""
    video = tmp_path / "film.mkv"
    video.write_bytes(b"")
    with at_idle_priority():
        t = threading.Thread(target=list_embedded_tracks, args=(video,))
        t.start()
        t.join()
    rec = _records(fake_probe)[0]
    assert rec["nice"] == os.nice(0) and not rec["idle"]  # not through the launcher at all


def test_a_cancel_kills_the_probe_in_flight(fake_probe, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_PROBE_HANG", "1")
    video = tmp_path / "film.mkv"
    video.write_bytes(b"")

    def running() -> bool:
        return fake_probe.exists() and fake_probe.read_text().endswith("\n")

    with pytest.raises(Cancelled), at_idle_priority(running):
        list_embedded_tracks(video)
    with pytest.raises(ProcessLookupError):
        os.kill(_records(fake_probe)[0]["pid"], 0)


def test_cancelled_is_not_a_runtime_error():
    """Callers treat RuntimeError as "no subtitles here"; a cancel must not look like it."""
    assert not issubclass(Cancelled, RuntimeError)


def test_idle_children_run_in_a_private_folder(monkeypatch):
    # JB-12 (review 2): they ran in the shared temp folder, first on their import path
    # (python -m), where any local user could plant a quipclipper package.
    seen = {}

    class Proc:
        returncode = 0

        def __init__(self, argv, **kw):
            seen.update(kw)

        def communicate(self, timeout=None):
            return "", ""

        def poll(self):
            return 0

    monkeypatch.setattr(subtitles.subprocess, "Popen", Proc)
    with at_idle_priority():
        subtitles._run(["true"], 5)
    cwd = Path(seen["cwd"])
    assert cwd.resolve() != Path(subtitles.tempfile.gettempdir()).resolve()
    assert stat.S_IMODE(cwd.stat().st_mode) == 0o700 and not any(cwd.iterdir())
