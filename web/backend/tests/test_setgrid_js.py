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
from waits import PATIENCE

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
const drops = (extra.drops || []).map(([rows, x, y, slop]) => G.dropAt(rows, x, y, slop));
const stays = (extra.stays || []).map(([grid, i, t]) => G.staysPut(grid, i, t));
const sizes = (extra.sizes || []).map(([t, room, s]) => G.titleSize(t, room, s, (w, px) => w.length * px));
process.stdout.write(JSON.stringify({ out, moves, after, drops, stays, sizes }));
"""


def _node(cases: list, extra: dict) -> dict:
    proc = subprocess.run([NODE, "-e", RUNNER, str(FRONTEND / "setgrid.js"), json.dumps(extra)],
                          input=json.dumps(cases), capture_output=True, text=True, timeout=PATIENCE)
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
           "pausable": [True, False], "one_shot": ["yes", "no"],
           "vamp": [[0.5, 1.75], "0.25,0.3", [1.1, 1.15], "off", None, [3, 1], "x", [0, 2.0004]],
           "picture": [f"media/{1:064x}.png", f"media/{2:064x}.jpg", "media/a.flac", "x", "off", None],
           "picture_layer": ["overlay", "x"], "picture_fit": ["fit", "fill", None],
           "picture_opacity": [0.5, "0.25", 7, "x"]}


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


@needs_frontend
@needs_node
def test_where_a_dragged_pad_lands():
    """dropAt turns a point on the drawn board into a drop target, for mouse and touch."""
    def slot(left, blank=False):
        return {"left": left, "right": left + 60, "blank": blank}
    rows = [{"top": 10, "bottom": 80, "slots": [slot(0), slot(70, True), slot(140)]},
            {"top": 90, "bottom": 160, "slots": [slot(0), slot(70)]}]
    points = {
        (10, 40): {"kind": "gap", "row": 0, "at": 0},    # a pad's left half: before it
        (50, 40): {"kind": "gap", "row": 0, "at": 1},    # its right half: after it
        (100, 40): {"kind": "slot", "row": 0, "at": 1},  # a blank: fill it
        (137, 40): {"kind": "gap", "row": 0, "at": 2},   # between two slots: the nearer
        (300, 120): {"kind": "gap", "row": 1, "at": 2},  # past the row's end
        (30, 85): {"kind": "row", "row": 1},             # between rows: a new row
        (30, 5): {"kind": "row", "row": 0},
        (30, 165): {"kind": "row", "row": 2},
        (30, 200): None,                                 # off the board
        (30, 75): {"kind": "gap", "row": 0, "at": 0},
    }
    drops = [[rows, x, y, 0] for x, y in points]
    drops += [[rows, 30, 75, 7], [[], 5, 5, 0]]  # a finger's wider band; an empty board
    g = [[0, None, 1], [2]]
    stays = [[g, 0, {"kind": "gap", "row": 0, "at": 0}], [g, 0, {"kind": "gap", "row": 0, "at": 1}],
             [g, 0, {"kind": "slot", "row": 0, "at": 1}], [g, 0, {"kind": "row", "row": 0}],
             [g, 2, {"kind": "row", "row": 1}], [g, 2, {"kind": "row", "row": 2}],
             [g, 2, {"kind": "row", "row": 0}]]
    got = _node([], {"moves": [], "after": [], "drops": drops, "stays": stays})
    assert got["drops"] == [*points.values(), {"kind": "row", "row": 1}, None]
    assert got["stays"] == [True, True, False, False, True, True, False]


@needs_frontend
@needs_node
def test_a_title_shrinks_until_its_longest_word_fits():
    """titleSize, with a stand-in font whose every letter is as wide as its size."""
    sizes = [10, 8, 6]
    got = _node([], {"moves": [], "after": [], "sizes": [
        ["Red Alert", 51, sizes],     # its longest word just fits
        ["Red Alert", 50, sizes],     # a pixel short: a size down
        ["Frequencies", 67, sizes],
        ["Frequencies", 60, sizes],   # too long at any size: the smallest, and it breaks
        ["Yellow-Alert", 71, sizes],  # a line may turn after the hyphen
        ["", 20, sizes]]})["sizes"]
    assert got == [{"size": 10, "breaks": False}, {"size": 8, "breaks": False},
                   {"size": 6, "breaks": False}, {"size": 6, "breaks": True},
                   {"size": 10, "breaks": False}, {"size": 10, "breaks": False}]


@needs_frontend
@needs_node
def test_moving_and_removing_pads_leaves_links_to_other_sets_alone():
    link = {"set": 1, "hosted_set": "0f1e2d3c4b5a6978", "hosted_tile": "ab"}
    whole = {"set": 1, "hosted_set": "0f1e2d3c4b5a6978"}
    manifest = {"sets": [{"name": "S", "tiles": [
        {"title": "Stop", "file": "", "action": {"targets": [link, {"set": 0, "tile": 2}, whole]}},
        {"title": "A", "file": "media/a", "hosted_id": "cd"}, {"title": "B", "file": "media/b"}]}]}
    ops = [{"op": "move", "tile": 1, "to": {"kind": "row", "row": 0}}, {"op": "remove", "tile": 2}]
    js = [step["manifest"] for step in _node([{"manifest": manifest, "ops": ops}],
                                             {"moves": [], "after": []})["out"][0]]
    assert js == [step["manifest"] for step in _python(manifest, ops)]
    tiles = js[1]["sets"][0]["tiles"]
    assert tiles[0]["hosted_id"] == "cd"
    assert tiles[1]["action"]["targets"] == [link, whole]


@needs_frontend
@needs_node
def test_the_inspector_names_what_an_action_is_on():
    sid = "0f1e2d3c4b5a6978"
    tiles = [{"title": "A"}, {}]

    def report(tile, state, name="Bridge", title=None, of=sid):
        return {"hosted_set": of, "hosted_tile": tile, "state": state, "set_name": name,
                "title": title}
    links = [report("x", "ok", title="Engage"), report(None, "ok"), report("y", "tile_gone"),
             report("z", "set_gone", None, of="f" * 16)]
    tile = {"action": {"targets": [
        {"set": 0, "tile": 0}, {"tile": 1}, {"set": 0}, {"set": 0, "tile": 9},
        {"set": 1, "hosted_set": sid, "hosted_tile": "x"}, {"set": 1, "hosted_set": sid},
        {"set": 1, "hosted_set": sid, "hosted_tile": "y"},
        {"set": 1, "hosted_set": "f" * 16, "hosted_tile": "z"}, {"set": 3}]}}
    script = ("const G = require(process.argv[1]); const [t, a, l] = JSON.parse(process.argv[2]);"
              "process.stdout.write(JSON.stringify([G.targetNames(t, a, l), "
              "G.targetNames({}, a, l)]));")
    proc = subprocess.run([NODE, "-e", script, str(FRONTEND / "setgrid.js"),
                           json.dumps([tile, tiles, links])],
                          capture_output=True, text=True, timeout=PATIENCE)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [[
        "“A”", "an untitled pad", "every pad of this set", "a pad that isn't there",
        "“Engage” in the set “Bridge”", "every pad of the set “Bridge”",
        "a pad that is no longer in the set “Bridge”", "a set that is no longer on this server",
        "a set that isn't there"], []]


@needs_frontend
def test_a_pad_is_dragged_with_pointer_events():
    """The browser's own drag and drop never starts from a touch, so a pad must not go back
    to it, and a held pad must stop the page from scrolling."""
    js = (FRONTEND / "app.js").read_text()
    assert "draggable" not in js and "dragstart" not in js
    for event in ("pointerdown", "pointermove", "pointerup", "pointercancel"):
        assert f'$("set-board").addEventListener("{event}"' in js
    assert re.search(r'\$\("set-board"\)\.addEventListener\("touchmove".*\{ passive: false \}', js)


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


def _call(calls: list) -> list:
    """The results of setgrid.js functions: ``calls`` is ``[[name, *args], ...]``."""
    script = ("const G = require(process.argv[1]); const calls = JSON.parse(process.argv[2]);"
              "process.stdout.write(JSON.stringify(calls.map(([f, ...a]) => G[f](...a) ?? null)));")
    proc = subprocess.run([NODE, "-e", script, str(FRONTEND / "setgrid.js"), json.dumps(calls)],
                          capture_output=True, text=True, timeout=PATIENCE)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_frontend
@needs_node
def test_the_vamp_that_plays_is_its_part_inside_the_trim():
    assert _call([
        ["vampOf", {"vamp": [1, 2]}, 10],
        ["vampOf", {"vamp": [1, 2], "trim_start": 1.5}, 10],
        ["vampOf", {"vamp": [1, 2], "trim_end": 1.25}, 10],
        ["vampOf", {"vamp": [1, 2]}, 1.5],            # a shorter clip
        ["vampOf", {"vamp": [1, 2], "trim_end": 1.01}, 10],
        ["vampOf", {"vamp": "x"}, 10], ["vampOf", {}, 10],
    ]) == [[1, 2], [1.5, 2], [1, 1.25], [1, 1.5], None, None, None]


@needs_frontend
@needs_node
def test_both_edit_a_picture_alike():
    rng = random.Random(283)
    fields = [f for f in _VALUES if f.startswith("picture")]
    cases = []
    for _ in range(40):
        tile = {"file": "", "picture": "media/a.gif", "picture_fit": "later", "kept": 1}
        ops = [{"op": "set", "tile": 0, "field": (f := rng.choice(["picture", *fields])),
                "value": rng.choice(_VALUES[f])} for _ in range(8)]
        cases.append({"manifest": {"sets": [{"name": "S", "tiles": [tile]}]}, "ops": ops})
    assert _agree(cases) > 150


@needs_frontend
@needs_node
def test_the_picture_that_is_drawn():
    default = {"name": "a.png", "layer": "underlay", "fit": "fill", "opacity": 0.35}
    assert _call([["pictureOf", t] for t in (
        {}, {"picture": "/etc/a.png"}, {"picture": "media/a.png"},
        {"picture": "media/a.png", "picture_layer": "overlay", "picture_fit": "fit", "picture_opacity": 3},
        {"picture": "media/a.png", "picture_layer": "x", "picture_opacity": "x"})]) == [
            None, None, default, {**default, "layer": "overlay", "fit": "fit", "opacity": 1}, default]


@needs_frontend
@needs_node
def test_where_playback_is_in_a_loop():
    assert _call([
        ["playPos", 0.5, 0.25, None], ["playPos", 0.5, -1, None],
        ["playPos", 0, 1.5, [1, 2]],     # into the vamp
        ["playPos", 0, 2.25, [1, 2]],    # round once
        ["playPos", 0, 5, [1, 2]],       # exactly round
        ["playPos", 1.5, 1, [1, 2]],
    ]) == [0.75, 0.5, 1.5, 1.25, 1, 1.5]


def _agree(cases: list) -> int:
    """Both models make the same of each ``{manifest, ops}``; how many operations applied."""
    applied = 0
    for case, js in zip(cases, _node(cases, {"moves": [], "after": []})["out"], strict=True):
        py = _python(case["manifest"], case["ops"])
        assert json.loads(json.dumps(py)) == js, case
        applied += sum("manifest" in step for step in py)
    return applied


@needs_frontend
@needs_node
def test_both_edit_markers_alike():
    rng = random.Random(281)
    cases = []
    for _ in range(60):
        tile = {"file": "media/a.flac", "title": "T", "kept": {"x": 1}}
        if rng.random() < 0.6:
            tile["markers"] = [{"name": f"Marker {k + 2}", "at": k * 0.7, "kept": k}
                               for k in range(rng.randint(1, 3))]
        ops = []
        for _ in range(8):
            op = {"op": "marker", "tile": 0, "do": rng.choice(["add", "add", "set", "set", "remove"])}
            if op["do"] != "add":
                op["marker"] = rng.randint(-1, 4)
            if op["do"] != "remove":
                op["at"] = rng.choice([0, 0.7, "1.25", 3.0004, -1, "x", None])
                op["name"] = rng.choice([None, "", "Solo", " solo ", "marker 2", "É", "a\nb"])
            ops.append(op)
        cases.append({"manifest": {"sets": [{"name": "S", "tiles": [tile]}]}, "ops": ops})
    assert _agree(cases) > 150


@needs_frontend
@needs_node
def test_both_edit_subtitles_alike():
    rng = random.Random(284)
    early, late = [0, 0.7, "1.25", 2.0004, 4.75, "x"], [1.3, 3.3333, "4.5", 9, 12.5, None]
    texts = [None, None, None, "Make it so", "Two words", "three little words", " a\u00a0b\x85c\x1cd\ufeff ", "one\r\ntwo\n\nthree", "", "É 🖖 x", "words " * 100,
             "w " * 201, "y" * 70, 7]
    cases = []
    for _ in range(120):
        lines = []
        for k in range(rng.randint(1, 4)):
            line = {"start": k * 1.1, "end": k * 1.1 + rng.choice([0.9, 1.5]), "text": "two words", "kept": k}
            if rng.random() < 0.5:
                line["words"] = [{"start": k * 1.1, "end": k * 1.1 + 0.4, "text": "two", "p": 0.5},
                                 {"start": k * 1.1 + 0.4, "end": line["end"], "text": "words"}]
            if rng.random() < 0.3:
                line["machine"] = rng.choice([True, False, None, {}, {"kind": "machine"}])
            lines.append(line)
        if rng.random() < 0.1:
            lines.append({"text": "no times"})
        tile = {"file": "media/a.flac", "title": "T", "cues": lines, "cues_source": {"kind": "srt"}}
        ops = []
        for _ in range(8):
            op = {"op": "subtitle", "tile": 0, "text": rng.choice(texts),
                  "do": rng.choice(["add", "add", "set", "set", "set", "set", "remove"])}
            if op["do"] != "add":
                op["line"] = rng.randint(0, 3)
            for key in rng.choice([["start", "end"], ["start"], ["end"], ["at"], ["at"], []]):
                op[key] = rng.choice(late if key == "end" else early)
            ops.append(op if rng.random() < 0.97 else {"op": "subtitle", "tile": 0, "do": "clear"})
        cases.append({"manifest": {"sets": [{"name": "S", "tiles": [tile]}]}, "ops": ops})
    assert _agree(cases) > 250


@needs_frontend
@needs_node
def test_both_edit_actions_alike():
    rng = random.Random(282)
    sid = "0f1e2d3c4b5a6978"
    places = [{}, {"tile": 1}, {"tile": 0}, {"tile": 9}, {"hosted_set": sid}, {"hosted_set": "x"},
              {"hosted_set": sid, "hosted_tile": "ab"}, {"hosted_set": sid, "tile": 1}, None, 3]
    cases = []
    for _ in range(80):
        tile = {"file": "", "title": "T", "kept": {"x": 1}}
        if rng.random() < 0.7:
            tile["action"] = {"kind": rng.choice(["fade", "release", "later"]), "kept": 2, "targets": [
                {**rng.choice([{"set": 0, "tile": 1}, {"set": 1, "hosted_set": sid}]), "kept": k}
                for k in range(rng.randint(0, 3))]}
        ops = []
        for _ in range(8):
            op = {"op": rng.choice(["target", "target", "target", "action", "add"])}
            if op["op"] == "add":
                op["action"] = rng.choice(["play", "stop", "x"])
            else:
                op["tile"] = rng.choice([0, 0, 0, 0, 0, 1])   # 1 plays a clip
            if op["op"] == "action":
                op |= {"do": rng.choice(["set", "set", "set", "remove"]),
                       "kind": rng.choice([None, "play", "pause", "play_on", "x"]),
                       "fade": rng.choice([None, 0, "2.5", 1.0004, 99, "x"])}
            elif op["op"] == "target":
                op |= {"do": rng.choice(["add", "add", "set", "move", "remove"]),
                       "to": rng.choice(places), "target": rng.randint(-1, 3),
                       "at": rng.randint(-1, 3), "offset": rng.choice([None, 0, "1.25", 4000, -1, "x"])}
            ops.append(op)
        cases.append({"manifest": {"sets": [{"name": "S", "tiles": [
            tile, {"file": "media/a.flac", "title": "A"}]}]}, "ops": ops})
    assert _agree(cases) > 200


@needs_frontend
@needs_node
def test_what_an_action_does_is_read_as_leadstinger_reads_it():
    assert _call([["kindOf", t] for t in (
        {}, {"action": None}, {"action": "x"}, {"action": {}}, {"action": {"kind": "stop"}},
        {"action": {"kind": "release"}}, {"action": {"kind": "later"}})]) == [
            None, None, None, "fade", "stop", "play_on", "later"]
