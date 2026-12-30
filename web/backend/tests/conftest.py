import sys

import pytest

from quipclipper import idle, transcribe
from quipclipper import updates as upd


@pytest.fixture(autouse=True)
def _no_github(monkeypatch):
    """No test asks GitHub: an app whose daily check for updates (M24) fires during a test
    gets "unreachable". test_update_api.py replaces these with its own fakes."""
    def offline(*args, **kwargs):
        raise upd.CheckError("tests don't reach GitHub")

    monkeypatch.setattr(upd, "fetch_latest", offline)
    monkeypatch.setattr(upd, "fetch_tag_commit", offline)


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
