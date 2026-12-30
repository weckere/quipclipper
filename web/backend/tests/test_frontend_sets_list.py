"""The sets list on a phone: a set's name and details wrapped one letter per line.

The row wraps, but the name's button had ``flex: 1`` (a basis of 0), so it shrank to nothing
beside its four actions instead of sending them to the next line. There's no browser in the
tests, so this reads ``styles.css``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
pytestmark = pytest.mark.skipif(not (FRONTEND / "styles.css").exists(),
                                reason="web/frontend is not part of this source tree")


def test_a_sets_name_keeps_a_width_so_its_actions_wrap_below():
    css = (FRONTEND / "styles.css").read_text()
    assert re.search(r"^\.set-entry \{[^}]*flex-wrap: wrap", css, re.M)
    rules = re.findall(r"^\.set-entry \.entry-main \{([^}]*)\}", css, re.M)
    assert len(rules) == 1
    basis = re.search(r"flex: 1 1 ([\d.]+)rem", rules[0])
    # Wide enough to read, and no wider than the row on a 320 px screen (280 px).
    assert basis and 10 <= float(basis.group(1)) <= 17.5
