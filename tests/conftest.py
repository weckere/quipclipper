import sys

import pytest

from quipclipper import client, idle, transcribe


def pytest_configure(config):
    config.addinivalue_line("markers", "real_idle: keep the real idle launcher, for the "
                                       "tests about it")


@pytest.fixture(autouse=True)
def _isolate_cli_settings(tmp_path, monkeypatch):
    """Keep the CLI away from the developer's real settings file and server."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))  # update.check's answer
    for var in ("QC_URL", "QC_API_TOKEN", "QC_API_TOKEN_FILE", "QC_BUILD_COMMIT", "QC_INSTALL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _commands_look_again_at_once(monkeypatch):
    """A CLI command that follows a job looks at it every second; here, with no pause worth
    the name between looks."""
    monkeypatch.setitem(client.wait_job.__kwdefaults__, "poll", 0.01)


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
def _idle_children_run_at_normal_priority(request, monkeypatch):
    """What the app runs at idle priority (ffmpeg, ffprobe, whisper-cli) runs at normal
    priority here: on a busy machine an idle child gets next to no CPU, so any limit on the
    wait for it fails. The launcher itself is tested in
    test_idle_subprocess.py, under the ``real_idle`` marker."""
    if request.node.get_closest_marker("real_idle"):
        return

    def wrap(argv):
        return [sys.executable, "-c", _AT_NORMAL_PRIORITY, *argv]

    monkeypatch.setattr(idle, "wrap", wrap)
    monkeypatch.setattr(transcribe, "idle_argv", wrap)  # the same function, bound at import
