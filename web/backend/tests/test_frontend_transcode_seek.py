"""Seeks on the player's HLS (a file the browser can't play as it is). Its playlist is a VOD
playlist of the whole file from the first request (D-149, ``test_hls_segments.py``), so the
element can seek anywhere at once. What can still lose a seek is making it before the element
has metadata, so ``seekPlayer`` makes such a seek again once it does; one made before hls.js
itself has loaded becomes the place the stream starts.

There's no JS runtime in the tests, so these read ``app.js``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[2]
FRONTEND = WEB / "frontend"
pytestmark = pytest.mark.skipif(not (FRONTEND / "app.js").exists(),
                                reason="web/frontend is not part of this source tree")


def _js() -> str:
    return (FRONTEND / "app.js").read_text()


def _function(name: str, src: str | None = None, indent: str = "") -> str:
    m = re.search(rf"^{indent}(?:async )?function {name}\(.*?^{indent}}}", src or _js(), re.M | re.S)
    assert m, f"no function {name} in app.js"
    return m.group(0)


def _open_item() -> str:
    return _function("openItem")


def test_a_seek_before_the_metadata_is_made_again_once_it_arrives():
    seek = _function("seekPlayer")
    # Every seek is made at once, whatever the source; none waits for a transcode.
    assert seek.index("player.currentTime = t;") < seek.index("if (")
    assert "setInterval" not in seek and "player.pause()" not in seek
    # The re-seek keeps whether to play, happens once, and never lands in another item.
    assert re.search(r"const item = currentItem;\n"
                     r'\s+player\.addEventListener\("loadedmetadata", \(\) => \{\n'
                     r"\s+if \(currentItem === item\) seekPlayer\(t, play\);\n"
                     r"\s+\}, \{ once: true \}\);", seek)


def test_every_seek_on_an_hls_source_goes_through_seek_player():
    seek_to = _function("seekTo")
    assert "seekPlayer(seconds, true)" in seek_to
    item = _open_item()
    start_hls = _function("startHls", item, indent="  ")
    assert "if (at) seekPlayer(at, autoplay)" in start_hls  # a link's t=, a reload's position
    seek_abs = _function("seekAbs", item, indent="  ")
    assert "seekPlayer(t, autoplay)" in seek_abs  # the transport and the range loop
    assert "() => seekPlayer(seekTarget, false)" in item  # Safari's own HLS (iOS)
    # Nothing in the item sets the element's clock past seekPlayer.
    assert not re.search(r"player\.currentTime = (at|t|seekTarget|seconds)\b",
                         start_hls + seek_abs + seek_to)


def test_a_seek_made_before_hls_js_has_loaded_is_where_the_stream_starts():
    """There is no source yet to seek, or still the last item's: such a seek lost to the
    link's t=, and was dropped when hls.js didn't load and the pipe took over."""
    seek = _function("seekPlayer")
    assert re.search(r"if \(hlsWait\) \{\n\s+hlsWait\.at = t;\n\s+hlsWait\.autoplay = play;\n"
                     r"\s+\} else if \(player\.readyState < 1\)", seek)
    # The last item may have been on the pipe: its src doesn't make this one's seek a reload.
    assert "if (!hlsWait && (transcodeOffset > 0 ||" in _function("seekTo")
    start_hls = _function("startHls", _open_item(), indent="  ")
    loaded = start_hls.index("loadHlsLib().then(")
    assert start_hls.index("const wait = hlsWait = { at, autoplay };") < loaded
    # Read once the library is in, before anything uses them: the playlist, startPosition,
    # the first seek.
    taken = start_hls.index("({ at, autoplay } = wait);")
    assert loaded < taken < start_hls.index("hlsDesktopUrl(at)") < start_hls.index("startPosition: at")
    failed = start_hls[start_hls.index(".catch("):]
    assert "fallbackToPipe(wait.at, wait.autoplay)" in failed
    assert "loadTranscode(at || 0, autoplay)" in _function("fallbackToPipe", _open_item(), indent="  ")
    # An item that is closed or replaced takes its wait with it.
    assert "hlsWait = null;" in _function("destroyHls")


def test_the_seek_bar_spans_the_probed_duration_under_hls_js():
    start_hls = _function("startHls", _open_item(), indent="  ")
    # hls.js keeps an override over the playlist's duration (MediaSource duration).
    assert "overrides: { duration: probedDuration }" in start_hls
    assert "probedDuration > 0" in start_hls  # an unprobed file attaches as before
    attach = start_hls.index("inst.attachMedia(")
    assert start_hls.index("inst.loadSource(url)") < attach
