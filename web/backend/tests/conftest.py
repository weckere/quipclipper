import sys
import threading

import pytest

from quipclipper import client, idle, transcribe
from quipclipper import updates as upd


@pytest.fixture(autouse=True)
def _no_github(monkeypatch):
    """No test asks GitHub: an app whose daily check for updates (M24) fires during a test
    gets "unreachable". test_update_api.py replaces these with its own fakes."""
    def offline(*args, **kwargs):
        raise upd.CheckError("tests don't reach GitHub")

    monkeypatch.setattr(upd, "fetch_latest", offline)
    monkeypatch.setattr(upd, "fetch_tag_commit", offline)


@pytest.fixture(autouse=True)
def _commands_look_again_at_once(monkeypatch):
    """A CLI command that follows a job looks at it every second; here, with no pause worth
    the name between looks."""
    monkeypatch.setitem(client.wait_job.__kwdefaults__, "poll", 0.01)


@pytest.fixture
def hold():
    """Makes events for a fake to block on until the test has seen what it came for. The
    fake waits with no limit of its own: a limit would let go by itself on a slow machine,
    and a test that fails before its ``set()`` leaves nothing blocked, as the end of the
    test sets them all."""
    made: list[threading.Event] = []

    def make() -> threading.Event:
        made.append(threading.Event())
        return made[-1]

    yield make
    for event in made:
        event.set()


# The idle launcher minus the lowering: the same interpreter, import path, folder and exec.
# QC_TEST_IDLE tells the command (and a fake can record) that it would have run idle.
_AT_NORMAL_PRIORITY = """\
import os, sys
from quipclipper import idle
def lower_priority():
    os.environ["QC_TEST_IDLE"] = "1"
    return ["nice19"]
idle.lower_priority = lower_priority
idle.main(sys.argv[1:])
"""


@pytest.fixture(autouse=True)
def _idle_children_run_at_normal_priority(monkeypatch):
    """What the app runs at idle priority (ffmpeg, ffprobe, whisper-cli) runs at normal
    priority here: on a busy machine an idle child gets next to no CPU, so any limit on the
    wait for it fails. The launcher itself is tested in the
    engine's suite (tests/test_idle_subprocess.py)."""
    def wrap(argv):
        return [sys.executable, "-c", _AT_NORMAL_PRIORITY, *argv]

    monkeypatch.setattr(idle, "wrap", wrap)
    monkeypatch.setattr(transcribe, "idle_argv", wrap)  # the same function, bound at import
