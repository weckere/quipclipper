"""The web set editor's model (``web/frontend/setgrid.js``) makes the same changes as the
CLI's (``src/quipclipper/setedit.py``, ``sets.edit``), M28.

Runs the JavaScript under node: skipped where there is no node or no frontend (the Nix
build packages web/backend alone). The operation sequences come from a seeded generator,
so every run checks the same thousand-odd edits.
"""

from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from quipclipper import setedit as se

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
NODE = shutil.which("node")
needs_frontend = pytest.mark.skipif(not (FRONTEND / "setgrid.js").exists(),
                                    reason="web/frontend is not part of this source tree")
needs_node = pytest.mark.skipif(NODE is None, reason="no node to run the frontend's JavaScript")

# Reads [{manifest, ops}] on stdin; prints, for each, every step's manifest or its error.
RUNNER = r"""
const G = require(process.argv[1]);
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = cases.map(({ manifest, ops }) => {
  let m = manifest;
  return ops.map((op) => {
    try { m = G.apply(m, op); return { manifest: m }; }
    catch (e) { if (!(e instanceof G.EditError)) throw e; return { error: true }; }
  });
});
const extra = JSON.parse(process.argv[2]);
const moves = extra.moves.map(([grid, i, key]) => G.rowMove(grid, i, key));
const after = extra.after.map(([grid, i, t]) => G.placeAfterTake(grid, i, t));
process.stdout.write(JSON.stringify({ out, moves, after }));
"""


def _node(cases: list, extra: dict) -> dict:
    proc = subprocess.run([NODE, "-e", RUNNER, str(FRONTEND / "setgrid.js"), json.dumps(extra)],
                          input=json.dumps(cases), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _python(manifest: dict, ops: list) -> list:
    out, m = [], manifest
    for op in ops:
        try:
            m = se.apply(m, op)
            out.append({"manifest": m})
        except se.EditError:
            out.append({"error": True})
    return out


def _board(rng: random.Random) -> dict:
    n = rng.randint(0, 9)
    rows, left = [], n
    while left:
        k = rng.randint(1, left)
        rows.append(k)
        left -= k
    blanks = [[r, rng.randint(0, 4)] for r in range(len(rows)) if rng.random() < 0.4]
    tiles = [{"file": f"media/{i:064x}.flac", "title": f"T{i}", "unknown": {"i": i}}
             for i in range(n)]
    if n > 2:
        tiles[0]["action"] = {"kind": "stop", "targets": [{"set": 0, "tile": n - 1},
                                                          {"set": 0, "tile": 1}]}
    the_set = {"name": "S", "columns": rng.randint(1, 6), "tiles": tiles,
               "future": [1, {"a": None}]}
    if rows and rng.random() < 0.8:
        the_set["rows"] = rows
    if blanks:
        the_set["blanks"] = blanks
    return {"format": "leadstinger-set", "version": 3, "sets": [the_set], "top": "kept"}


_VALUES = {"title": ["Red Alert", "", "x" * 300], "emoji": ["🖖", " ", ""],
           "color": ["teal", "gray", "chartreuse"], "trim_start": [0, 0.25, "1.5", -3],
           "trim_end": [None, 2.0005, "3", 0.1], "volume": [0, 0.7777, 2, "x"],
           "muted": [True, "off"], "gain_db": [-30, 3.3, 0], "fade_in": [0, 0.5, 12],
           "fade_out": [1, 0], "loop": [True, False, "on"], "hold": [True, "off"],
           "pausable": [True, False], "one_shot": ["yes", "no"]}


def _op(rng: random.Random, n: int) -> dict:
    tile = rng.randint(-1, n)  # sometimes out of range: both must refuse it
    kind = rng.choice(["move", "move", "move", "blank", "unblank", "remove", "set", "set",
                       "add", "file", "name"])
    if kind == "move":
        to = rng.choice(["gap", "slot", "row"])
        place = {"kind": to, "row": rng.randint(0, 4)}
        if to != "row":
            place["at"] = rng.randint(0, 7)
        return {"op": "move", "tile": tile, "to": place}
    if kind in ("blank", "unblank"):
        return {"op": kind, "row": rng.randint(0, 3), "at": rng.randint(0, 5)}
    if kind == "remove":
        return {"op": "remove", "tile": tile}
    if kind == "set":
        field = rng.choice(sorted(_VALUES))
        return {"op": "set", "tile": tile, "field": field, "value": rng.choice(_VALUES[field])}
    if kind == "add":
        return {"op": "add", "file": f"media/{rng.randint(0, 99):064x}.wav",
                "title": rng.choice(["", " New "])}
    if kind == "file":
        return {"op": "file", "tile": tile, "file": f"media/{7:064x}.flac"}
    return {"op": "name", "value": rng.choice(["Bridge", "", " Crew "])}


@needs_frontend
@needs_node
def test_the_editor_and_the_cli_make_the_same_changes():
    rng = random.Random(28)
    cases = []
    for _ in range(150):
        m = _board(rng)
        n = len(m["sets"][0]["tiles"])
        cases.append({"manifest": m, "ops": [_op(rng, n) for _ in range(8)]})
    got = _node(cases, {"moves": [], "after": []})["out"]
    applied = 0
    for case, js in zip(cases, got):
        py = _python(case["manifest"], case["ops"])
        # JSON's numbers: 1 and 1.0 are the same value.
        assert json.loads(json.dumps(py)) == js, case
        applied += sum("manifest" in step for step in py)
    assert applied > 600, "the generator should make mostly valid edits"


@needs_frontend
@needs_node
def test_ctrl_arrow_places_and_drop_targets():
    g = [[0, None, 1], [2, 3]]
    moves = [[g, 0, "ArrowRight"], [g, 3, "ArrowUp"], [g, 0, "ArrowLeft"],
             [g, 1, "ArrowRight"], [g, 2, "ArrowUp"], [g, 3, "ArrowDown"],
             [[[0]], 0, "ArrowDown"], [g, 0, "Enter"]]
    after = [[g, 0, {"kind": "slot", "row": 0, "at": 2}],
             [g, 3, {"kind": "gap", "row": 1, "at": 0}],
             [g, 2, {"kind": "gap", "row": 1, "at": 2}],
             [g, 0, {"kind": "row", "row": 2}]]
    got = _node([], {"moves": moves, "after": after})
    assert got["moves"] == [
        {"kind": "gap", "row": 0, "at": 1},       # past the blank: they swap
        {"kind": "slot", "row": 0, "at": 1},      # up into the blank above
        None,                                     # the first slot of the first row
        {"kind": "gap", "row": 1, "at": 0},       # into the next row's start
        {"kind": "slot", "row": 0, "at": 0},
        {"kind": "row", "row": 2},                # past the last row: a row of its own
        None,                                     # alone already
        None,
    ]
    assert got["after"] == [{"kind": "slot", "row": 0, "at": 1},   # its own row closes up
                            {"kind": "gap", "row": 1, "at": 0},
                            {"kind": "gap", "row": 1, "at": 1},
                            {"kind": "row", "row": 2}]
    # And each is the move LeadStinger makes: Ctrl+Up on 3 fills the blank above.
    m = {"sets": [{"name": "S", "columns": 4, "rows": [2, 2], "blanks": [[0, 1]],
                   "tiles": [{"file": "", "title": str(i)} for i in range(4)]}]}
    up = se.apply(m, {"op": "move", "tile": 3, "to": got["moves"][1]})
    assert [t["title"] for t in up["sets"][0]["tiles"]] == ["0", "3", "1", "2"]


def _luminance(hex_colour: str) -> float:
    def lin(c: int) -> float:
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


@needs_frontend
def test_every_pad_colour_and_the_cli_agree_and_black_reads_on_each():
    js = (FRONTEND / "setgrid.js").read_text()
    names = re.findall(r'"(\w+)"', re.search(r"const COLORS = \[(.*?)\];", js, re.S).group(1))
    assert tuple(names) == se.COLORS
    fills = dict(re.findall(r'(\w+): "(#[0-9A-Fa-f]{6})"',
                            re.search(r"const COLOR_FILL = \{(.*?)\};", js, re.S).group(1)))
    assert set(fills) == set(se.COLORS)
    # The pads are lettered in black (styles.css --pad-ink): WCAG AA for text on each fill.
    low = {c: round((_luminance(f) + 0.05) / 0.05, 2) for c, f in fills.items()}
    assert min(low.values()) >= 4.5, low
