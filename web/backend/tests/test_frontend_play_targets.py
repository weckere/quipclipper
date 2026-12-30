"""Play on… and TV apps that pair while the page is open (M27).

The page read whether a play target is paired (``/api/config``'s ``play_targets``) once, at
load, so an app paired later wasn't offered, or asked for, until a reload. There's no JS
runtime in the tests, so these read ``app.js``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
pytestmark = pytest.mark.skipif(not (FRONTEND / "app.js").exists(),
                                reason="web/frontend is not part of this source tree")


def _js() -> str:
    return (FRONTEND / "app.js").read_text()


def _function(name: str) -> str:
    m = re.search(rf"^(?:async )?function {name}\(.*?^}}", _js(), re.M | re.S)
    assert m, f"no function {name} in app.js"
    return m.group(0)


def test_the_menu_asks_for_the_targets_each_time_it_opens():
    body = _function("openPlayOn")
    asked = body[body.index("Promise.allSettled(["):body.index("]);")]
    # Not only when the page already knew of one: that is what went stale.
    assert re.search(r'^\s+getJSON\("/api/play/targets"\),$', asked, re.M)
    assert "refreshClients()" in asked


def test_a_target_between_two_polls_is_still_offered():
    # `listening` is false for a moment between two normal polls.
    for name in ("openPlayOn", "renderPlayOn", "playOnDevice"):
        assert ".listening" not in _function(name)


def test_every_listing_of_the_paired_apps_updates_the_buttons():
    # The rule /api/config uses (test_play_targets.py).
    assert 'setPlayTargets(rows.some((c) => (c.scopes || []).includes("play.receive")))' \
        in _function("refreshClients")
    update = _function("setPlayTargets")
    for buttons in (".hit-play-on", "#play-on-btn", ".result-play-on"):
        assert buttons in update


@pytest.mark.parametrize("name", ["answerPair", "revokeClient", "refreshPairs", "openItem",
                                  "dialogueSearch", "toggleSettings"])
def test_what_can_change_or_show_the_targets_lists_the_apps(name):
    assert "refreshClients()" in _function(name)


def test_coming_back_to_the_tab_lists_the_apps_and_nothing_polls_for_them():
    js = _js()
    assert re.search(r"if \(!document\.hidden\) \{[^}]*refreshClients\(\);", js)
    assert not re.search(r"set(?:Timeout|Interval)\((?:async )?(?:\(\) => )?\{?\s*(?:await )?"
                         r"(?:refreshClients|openPlayOn)", js)
