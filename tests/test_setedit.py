"""The set editor's model (M28): LeadStinger's slot grid and the editor's operations.

``setedit.py`` is the CLI's copy (``sets.edit``); the web editor runs ``setgrid.js``, and
``web/backend/tests/test_setgrid_js.py`` checks the two agree. The grid cases come from
LeadStinger's own ``src/rows.rs`` tests.
"""

from __future__ import annotations

import copy

import pytest

from quipclipper import setedit as se


def titles(the_set: dict) -> list[list[str]]:
    """The grid by title, "_" for a blank."""
    g = se.grid_of(the_set)
    return [["_" if s is None else the_set["tiles"][s]["title"] for s in row] for row in g]


def board(rows, blanks=(), n=None, columns=4, **extra) -> dict:
    n = sum(rows) if n is None else n
    tiles = [{"file": f"media/{i:064x}.flac", "title": str(i)} for i in range(n)]
    return {"format": "leadstinger-set", "version": 3,
            "sets": [{"name": "B", "columns": columns, "rows": list(rows),
                      "blanks": [list(b) for b in blanks], "tiles": tiles, **extra}]}


def test_empty_rows_are_the_old_column_wrap():
    assert se.derive([], [], 5, 2) == [[0, 1], [2, 3], [4]]
    # Tiles beyond the stored rows fill the last row up to columns, then new rows.
    assert se.derive([1], [], 4, 2) == [[0, 1], [2, 3]]


def test_blanks_sit_in_their_rows_and_trailing_ones_stay():
    assert se.derive([2, 1], [[0, 1], [1, 1]], 3, 4) == [[0, None, 1], [2, None]]
    # A row whose pads ran out goes, with its blanks.
    assert se.derive([2, 2], [[1, 0]], 2, 4) == [[0, 1]]


def test_move_into_a_blank_a_gap_and_a_new_row():
    m = board([3, 2], blanks=[(0, 1)])
    s = m["sets"][0]
    assert titles(s) == [["0", "_", "1", "2"], ["3", "4"]]
    # Pad 4 into the blank: the blank is filled, its old row closes up.
    got = se.apply(m, {"op": "move", "tile": 4, "to": {"kind": "slot", "row": 0, "at": 1}})
    assert titles(got["sets"][0]) == [["0", "4", "1", "2"], ["3"]]
    # Pad 0 into the gap before slot 1 of row 1 (with 0 taken out, rows keep their numbers).
    got = se.apply(m, {"op": "move", "tile": 0, "to": {"kind": "gap", "row": 1, "at": 1}})
    assert titles(got["sets"][0]) == [["_", "1", "2"], ["3", "0", "4"]]
    # Pad 2 as a new last row.
    got = se.apply(m, {"op": "move", "tile": 2, "to": {"kind": "row", "row": 2}})
    assert titles(got["sets"][0]) == [["0", "_", "1"], ["3", "4"], ["2"]]
    assert got["sets"][0]["rows"] == [2, 2, 1] and got["sets"][0]["blanks"] == [[0, 1]]
    # A slot past a row's end: blanks fill the space up to it (D-190).
    got = se.apply(m, {"op": "move", "tile": 0, "to": {"kind": "slot", "row": 1, "at": 4}})
    assert titles(got["sets"][0]) == [["_", "1", "2"], ["3", "4", "_", "_", "0"]]


def test_a_row_a_moved_pad_leaves_empty_goes():
    m = board([1, 2])
    got = se.apply(m, {"op": "move", "tile": 0, "to": {"kind": "gap", "row": 1, "at": 0}})
    assert titles(got["sets"][0]) == [["0", "1", "2"]]
    assert got["sets"][0]["rows"] == [3] and "blanks" not in got["sets"][0]


def test_blanks_in_and_out_and_a_removed_pad():
    m = board([2, 2])
    got = se.apply(m, {"op": "blank", "row": 1, "at": 0})
    assert titles(got["sets"][0]) == [["0", "1"], ["_", "2", "3"]]
    got = se.apply(got, {"op": "unblank", "row": 1, "at": 0})
    assert titles(got["sets"][0]) == [["0", "1"], ["2", "3"]] and "blanks" not in got["sets"][0]
    with pytest.raises(se.EditError):
        se.apply(m, {"op": "unblank", "row": 0, "at": 0})  # a pad, not a blank
    with pytest.raises(se.EditError):
        se.apply(m, {"op": "blank", "row": 5, "at": 0})    # a row can't be all blanks
    got = se.apply(m, {"op": "remove", "tile": 1})
    assert titles(got["sets"][0]) == [["0"], ["2", "3"]]
    assert len(got["sets"][0]["tiles"]) == 3


def test_an_edit_changes_only_what_it_is_about():
    """The round trip the editor depends on: unknown set and tile fields, and fields the
    editor doesn't model, come back exactly as they were."""
    m = board([2, 1], blanks=[(0, 2)], future_set_field={"keep": [1, 2]},
              notes="Act one", locked=False)
    m["app"] = "LeadStinger 0.9"
    m["future_top"] = 1
    t0 = m["sets"][0]["tiles"][0]
    t0.update(cues=[{"start": 0, "end": 1, "text": "x"}], cues_source={"kind": "whisper"},
              hotkey="q", vamp=[1.0, 2.0], markers=[{"at": 1.5, "name": "hit"}],
              on_start=["/osc 1"], sends=[{"output": "Main", "gain_db": -3}],
              picture="media/" + "e" * 64 + ".png", some_new_tile_field={"nested": True})
    before = copy.deepcopy(m)
    ops = [{"op": "move", "tile": 2, "to": {"kind": "gap", "row": 0, "at": 0}},
           {"op": "set", "tile": 1, "field": "trim_start", "value": 0.5},
           {"op": "set", "tile": 1, "field": "trim_end", "value": "2.25"},
           {"op": "set", "tile": 1, "field": "title", "value": "Red Alert"},
           {"op": "set", "tile": 1, "field": "fade_in", "value": 0.2},
           {"op": "set", "tile": 1, "field": "hold", "value": "on"}]
    got = m
    for op in ops:
        got = se.apply(got, op)
    assert m == before, "apply never changes its input"
    s, s0 = got["sets"][0], before["sets"][0]
    assert {k: v for k, v in got.items() if k != "sets"} == \
        {k: v for k, v in before.items() if k != "sets"}
    assert {k: v for k, v in s.items() if k not in ("tiles", "rows", "blanks")} == \
        {k: v for k, v in s0.items() if k not in ("tiles", "rows", "blanks")}
    # Tile 2 moved to the front; tile 0 (now 1) was edited, and only where asked.
    assert s["tiles"][0] == s0["tiles"][2] and s["tiles"][2] == s0["tiles"][1]
    edited = s["tiles"][1]
    changed = {k for k in edited.keys() | s0["tiles"][0].keys()
               if edited.get(k) != s0["tiles"][0].get(k)}
    assert changed == {"trim_start", "trim_end", "title", "fade_in", "hold", "mode"}
    assert (edited["trim_start"], edited["trim_end"], edited["mode"]) == (0.5, 2.25, "hold")


def test_fields_are_written_as_leadstinger_writes_them():
    m = board([1])
    t = lambda m: m["sets"][0]["tiles"][0]  # noqa: E731
    got = se.apply(m, {"op": "set", "tile": 0, "field": "gain_db", "value": 30})
    assert t(got)["gain_db"] == 24.0  # clamped to ±24 dB
    got = se.apply(got, {"op": "set", "tile": 0, "field": "gain_db", "value": 0})
    assert "gain_db" not in t(got)    # a default is left out
    got = se.apply(got, {"op": "set", "tile": 0, "field": "loop", "value": True})
    assert t(got)["loop"] is True
    got = se.apply(got, {"op": "set", "tile": 0, "field": "loop", "value": "off"})
    assert "loop" not in t(got)
    got = se.apply(got, {"op": "set", "tile": 0, "field": "volume", "value": "0.8004"})
    assert t(got)["volume"] == 0.8
    with pytest.raises(se.EditError):
        se.apply(m, {"op": "set", "tile": 0, "field": "color", "value": "chartreuse"})
    with pytest.raises(se.EditError):
        se.apply(m, {"op": "set", "tile": 0, "field": "hotkey", "value": "q"})
    with pytest.raises(se.EditError):  # an end before the start
        se.apply(se.apply(m, {"op": "set", "tile": 0, "field": "trim_start", "value": 3}),
                 {"op": "set", "tile": 0, "field": "trim_end", "value": 2})


def test_press_options_override_the_old_mode():
    assert se.press_of({"mode": "restart"}) == {"hold": False, "pausable": False,
                                                "one_shot": True}
    assert se.press_of({"mode": "restart", "hold": True}) == {"hold": True, "pausable": False,
                                                              "one_shot": False}
    m = board([1])
    m["sets"][0]["tiles"][0]["mode"] = "pause"
    got = se.apply(m, {"op": "set", "tile": 0, "field": "hold", "value": True})
    tile = got["sets"][0]["tiles"][0]
    assert (tile["hold"], tile["pausable"], tile["mode"]) == (True, True, "hold")


def test_action_targets_follow_their_tiles():
    m = board([3])
    m["sets"][0]["tiles"][2]["action"] = {"kind": "stop", "targets": [
        {"set": 0, "tile": 0}, {"set": 0, "tile": 1}, {"set": 0}]}
    got = se.apply(m, {"op": "move", "tile": 0, "to": {"kind": "gap", "row": 0, "at": 2}})
    # Order now 1, 2, 0: the stop tile (now at 1) still stops what it stopped.
    targets = got["sets"][0]["tiles"][1]["action"]["targets"]
    assert targets == [{"set": 0, "tile": 2}, {"set": 0, "tile": 0}, {"set": 0}]
    got = se.apply(m, {"op": "remove", "tile": 0})
    assert got["sets"][0]["tiles"][1]["action"]["targets"] == [{"set": 0, "tile": 0},
                                                               {"set": 0}]


def test_add_a_pad_its_clip_and_the_name():
    m = board([], n=0)
    clip = "media/" + "a" * 64 + ".flac"
    got = se.apply(m, {"op": "add", "file": clip, "title": "New"})
    got = se.apply(got, {"op": "add", "file": clip})
    s = got["sets"][0]
    assert [t.get("title") for t in s["tiles"]] == ["New", None]
    assert [t["color"] for t in s["tiles"]] == ["red", "orange"]  # TileColor::nth
    got = se.apply(got, {"op": "file", "tile": 1, "file": "media/" + "b" * 64 + ".wav"})
    assert got["sets"][0]["tiles"][1]["file"].endswith(".wav")
    got = se.apply(got, {"op": "name", "value": " Bridge "})
    assert got["sets"][0]["name"] == "Bridge"
    with pytest.raises(se.EditError):
        se.apply(m, {"op": "add", "file": "Bridge/a.flac"})


def test_ctrl_arrow_moves_as_leadstinger_does():
    # rows.rs / app.rs row_move cases, reproduced through apply.
    m = board([2, 2], blanks=[(0, 1)])
    assert titles(m["sets"][0]) == [["0", "_", "1"], ["2", "3"]]
    # Ctrl+Right on 0: past the blank (they swap).
    got = se.apply(m, {"op": "move", "tile": 0, "to": {"kind": "gap", "row": 0, "at": 1}})
    assert titles(got["sets"][0]) == [["_", "0", "1"], ["2", "3"]]
    # Ctrl+Up on 3 (slot 1 of row 1): into the blank above.
    got = se.apply(m, {"op": "move", "tile": 3, "to": {"kind": "slot", "row": 0, "at": 1}})
    assert titles(got["sets"][0]) == [["0", "3", "1"], ["2"]]


@pytest.mark.parametrize("text, op", [
    ("move 3 slot 0:1", {"op": "move", "tile": 3, "to": {"kind": "slot", "row": 0, "at": 1}}),
    ("move 3 gap 1:0", {"op": "move", "tile": 3, "to": {"kind": "gap", "row": 1, "at": 0}}),
    ("move 0 row 2", {"op": "move", "tile": 0, "to": {"kind": "row", "row": 2}}),
    ("blank 0:3", {"op": "blank", "row": 0, "at": 3}),
    ("unblank 1:0", {"op": "unblank", "row": 1, "at": 0}),
    ("remove 4", {"op": "remove", "tile": 4}),
    ("set 2 title=Red Alert, again", {"op": "set", "tile": 2, "field": "title",
                                      "value": "Red Alert, again"}),
    ("set 2 trim_end=", {"op": "set", "tile": 2, "field": "trim_end", "value": ""}),
    ("add media/ab.flac Make it so", {"op": "add", "file": "media/ab.flac",
                                      "title": "Make it so"}),
    ("file 1 media/ab.flac", {"op": "file", "tile": 1, "file": "media/ab.flac"}),
    ("name Bridge crew", {"op": "name", "value": "Bridge crew"}),
    ('{"op": "remove", "tile": 1}', {"op": "remove", "tile": 1}),
])
def test_the_cli_spelling(text, op):
    assert se.parse_op(text) == op


@pytest.mark.parametrize("text", ["move 3 0:1", "move x slot 0:1", "blank 3", "set 2 title",
                                  "", "jump 3", "{nope"])
def test_bad_cli_operations_say_how_to_write_them(text):
    with pytest.raises(se.EditError):
        se.parse_op(text)


def one_tile(**fields) -> dict:
    m = board([1])
    m["sets"][0]["tiles"][0].update(fields)
    return m


def set_on(m: dict, field: str, value) -> dict:
    """Tile 0 after the editor sets ``field``."""
    return se.apply(m, {"op": "set", "tile": 0, "field": field, "value": value})["sets"][0]["tiles"][0]


def test_a_vamp_is_a_pair_inside_the_trim():
    m = one_tile(trim_start=0.5, trim_end=4)
    assert set_on(m, "vamp", [1, 2.5])["vamp"] == [1, 2.5]
    assert set_on(m, "vamp", "1, 2.5")["vamp"] == [1, 2.5]      # the CLI's spelling
    assert set_on(m, "vamp", "0.5,4")["vamp"] == [0.5, 4]       # the whole trim
    for bad in ([0.4, 2], [1, 4.1], [2, 1], [1, 1.049], [1.1, 1.15], [1], "1", "1,2,3", ["a", 2], 3):
        # 1.15 - 1.1 is a hair under 0.05, and LeadStinger drops such a vamp.
        with pytest.raises(se.EditError):
            set_on(m, "vamp", bad)
    for off in (None, "", "off"):
        assert "vamp" not in set_on(one_tile(vamp=[1, 2]), "vamp", off)
    # A trim finer than a millisecond doesn't put a vamp at its edge outside it.
    fine = one_tile(trim_start=0.50049, trim_end=3.99951)
    assert set_on(fine, "vamp", [0.50049, 3.99951])["vamp"] == [0.50049, 3.99951]


def test_moving_the_trims_start_cuts_a_vamp_leadstinger_would_drop():
    m = one_tile(vamp=[1.0, 2.0])
    assert set_on(m, "trim_start", 0.5)["vamp"] == [1.0, 2.0]
    assert set_on(m, "trim_start", 1.5)["vamp"] == [1.5, 2.0]
    assert "vamp" not in set_on(m, "trim_start", 1.96)
    assert set_on(m, "trim_end", 1.5)["vamp"] == [1.0, 2.0]    # it plays the part inside
    odd = one_tile(vamp={"future": 1})
    assert set_on(odd, "trim_start", 1.5)["vamp"] == {"future": 1}


PNG, GIF = f"media/{1:064x}.png", f"media/{2:064x}.gif"


def test_a_picture_comes_and_goes_with_its_settings():
    new = {"picture": PNG, "picture_layer": "underlay", "picture_fit": "fill", "picture_opacity": 0.35}
    got = set_on(one_tile(kept=1), "picture", PNG)
    assert {k: got.get(k) for k in new} == new and got["kept"] == 1
    m = one_tile(**{**new, "picture_fit": "fit", "picture_opacity": 0.8, "picture_layer": "later"})
    got = set_on(m, "picture", GIF)   # another one keeps how it is drawn, unknown words too
    assert [got[k] for k in new] == [GIF, "later", "fit", 0.8]
    assert set_on(m, "picture_layer", "overlay")["picture_layer"] == "overlay"
    assert set_on(m, "picture_opacity", "2")["picture_opacity"] == 1
    for off in (None, "", "off"):
        assert not [k for k in set_on(m, "picture", off) if k.startswith("picture")]
    for field, bad in (("picture", f"media/{1:064x}.flac"), ("picture", "/tmp/a.png"), ("picture", 3),
                       ("picture_fit", "stretch"), ("picture_layer", None), ("picture_opacity", "x")):
        with pytest.raises(se.EditError):
            set_on(m, field, bad)
    with pytest.raises(se.EditError):
        set_on(one_tile(), "picture_fit", "fit")   # LeadStinger writes none without a picture


def marker(m: dict, **op) -> list[dict]:
    """Tile 0's markers after one marker operation."""
    return se.apply(m, {"op": "marker", "tile": 0, **op})["sets"][0]["tiles"][0].get("markers")


def test_markers_stay_named_apart_and_in_time_order():
    m = one_tile(markers=[{"name": "Verse", "at": 1.5, "new": 1}, {"name": "Marker 3", "at": 4.0}])
    verse, third = m["sets"][0]["tiles"][0]["markers"]
    assert marker(m, do="add", at="2.0004") == [verse, {"name": "Marker 4", "at": 2.0}, third]
    assert marker(m, do="add", at=0, name=" Top ")[0] == {"name": "Top", "at": 0}
    assert marker(m, do="set", marker=0, at=5) == [third, {**verse, "at": 5}]
    assert marker(m, do="set", marker=0, name="VERSE")[0] == {**verse, "name": "VERSE"}
    assert marker(m, do="remove", marker=0) == [third]
    assert marker(one_tile(markers=[verse]), do="remove", marker=0) is None  # as LeadStinger writes none
    for bad in ({"do": "add", "at": 1, "name": "verse"}, {"do": "add", "at": "soon"},
                {"do": "set", "marker": 1, "name": "Verse"}, {"do": "set", "marker": 0, "name": " "},
                {"do": "set", "marker": 0}, {"do": "set", "marker": 2, "at": 1},
                {"do": "remove", "marker": -1}, {"do": "jump", "marker": 0}):
        with pytest.raises(se.EditError):
            marker(m, **bad)
    with pytest.raises(se.EditError):
        marker(one_tile(markers={"future": 1}), do="add", at=1)


@pytest.mark.parametrize("text, op", [
    ("marker 0 add 1.5", {"do": "add", "at": "1.5", "name": ""}),
    ("marker 0 add 1.5 Guitar solo", {"do": "add", "at": "1.5", "name": "Guitar solo"}),
    ("marker 0 set 2 at=3", {"do": "set", "marker": 2, "at": "3"}),
    ("marker 0 set 2 name=A = B", {"do": "set", "marker": 2, "name": "A = B"}),
    ("marker 0 remove 2", {"do": "remove", "marker": 2}),
])
def test_the_cli_spells_marker_operations(text, op):
    assert se.parse_op(text) == {"op": "marker", "tile": 0, **op}


@pytest.mark.parametrize("text", ["marker 0", "marker 0 set 1", "marker 0 set 1 color=red",
                                  "marker 0 remove 1 2", "marker 0 jump 1"])
def test_bad_marker_spellings_are_refused(text):
    with pytest.raises(se.EditError):
        se.parse_op(text)


def subs(m: dict, **op) -> list[dict]:
    """Tile 0's subtitle lines after one operation on them."""
    return se.apply(m, {"op": "subtitle", "tile": 0, **op})["sets"][0]["tiles"][0].get("cues")


def test_subtitle_lines_are_added_in_time_order():
    one, two = {"start": 1.0, "end": 2.0, "text": "One", "new": 1}, {"start": 4.0, "end": 5.0, "text": "Two"}
    m = one_tile(cues=[one, two], cues_source={"kind": "srt"})
    got = subs(m, do="add", start="2.5", end=3, text="  Make\tit \r\n\n so\x07 ")
    assert got == [one, {"start": 2.5, "end": 3, "text": "Make it\nso", "added": True}, two]
    # Without an end: 0.3 s a word, 0.8 to 6 s, or up to the next line.
    assert subs(m, do="add", start=2, text="a")[1]["end"] == 2.8
    assert subs(m, do="add", start=5, text="a b c d e")[2]["end"] == 6.5
    assert subs(m, do="add", start=3, text="a b c d e")[1]["end"] == 4
    assert subs(one_tile(), do="add", start=0, text="First")[0]["added"] is True
    for bad in ({"text": "x"}, {"start": 1, "text": " "}, {"start": 1, "text": None}, {"start": 1, "text": "words " * 100},
                {"start": 1, "text": "x " * 201}, {"start": 1, "end": 1, "text": "x"},
                {"start": 1, "end": 1.05, "text": "a b c d"}):
        with pytest.raises(se.EditError):
            subs(m, do="add", **bad)
    with pytest.raises(se.EditError):
        subs(one_tile(cues="later"), do="add", start=1, text="x")


def test_a_subtitle_line_moves_with_its_words_and_remembers_its_source():
    words = [{"start": 1.0, "end": 1.4, "text": "Make"}, {"start": 1.5, "end": 2.0, "text": "it", "p": 1}]
    line = {"start": 1.0, "end": 2.0, "text": "Make it", "words": words, "new": 1}
    m = one_tile(cues=[line, {"start": 1.2, "end": 1.3, "text": "Other"}])
    was = {"start": 1.0, "end": 2.0, "words": words}
    moved = subs(m, do="set", line=0, at=3)[1]
    assert moved == {"start": 3, "end": 4, "text": "Make it", "new": 1, "aligned": True, "source_timing": was,
                     "words": [{"start": 3, "end": 3.4, "text": "Make"}, {"start": 3.5, "end": 4, "text": "it", "p": 1}]}
    edge = subs(m, do="set", line=0, start=0.5, end="2.5")[0]
    assert (edge["words"][0]["start"], edge["words"][1]["end"], edge["source_timing"]) == (0.5, 2.5, was)
    again = subs(one_tile(cues=[edge]), do="set", line=0, end=3)[0]
    assert again["source_timing"] == was, "the source's own times, not the last ones"
    plain = subs(m, do="set", line=1, end=1.8)[1]
    assert plain == {"start": 1.2, "end": 1.8, "text": "Other", "source_timing": {"start": 1.2, "end": 1.3}}
    assert subs(m, do="set", line=0, at=1) == m["sets"][0]["tiles"][0]["cues"], "nothing moved, nothing marked"
    for bad in ({"start": 1.39}, {"end": 1.4}, {"end": 0.5}, {"at": 1, "end": 3}, {"at": "x"}, {}):
        with pytest.raises(se.EditError):
            subs(m, do="set", line=0, **bad)


def test_a_retyped_subtitle_line_keeps_word_times_it_can():
    words = [{"start": 1, "end": 1.4, "text": "Mace"}, {"start": 1.5, "end": 2, "text": "it"}]
    line = {"start": 1, "end": 2, "text": "Mace it", "words": words, "aligned": True,
            "machine": {"kind": "machine"}}
    m = one_tile(cues=[line])
    got = subs(m, do="set", line=0, text="Make\nit")[0]
    assert [w["text"] for w in got["words"]] == ["Make", "it"] and got["words"][0]["end"] == 1.4
    assert got["text"] == "Make\nit" and got["aligned"] and got["added"] and "machine" not in got
    got = subs(m, do="set", line=0, text="Make it so")[0]
    assert "words" not in got and "aligned" not in got and got["source_timing"]["words"] == words
    assert subs(m, do="set", line=0, text="Mace it") == [line]


def test_the_last_subtitle_line_takes_the_source_with_it():
    a, b = {"start": 1, "end": 2, "text": "A"}, {"start": 3, "end": 4, "text": "B"}
    m = one_tile(cues=[a, b], cues_source={"kind": "srt"}, kept=1)
    got = se.apply(m, {"op": "subtitle", "tile": 0, "do": "remove", "line": 0})["sets"][0]["tiles"][0]
    assert got["cues"] == [b] and got["cues_source"] == {"kind": "srt"}
    for op in ({"do": "clear"},):
        got = se.apply(m, {"op": "subtitle", "tile": 0, **op})["sets"][0]["tiles"][0]
        assert "cues" not in got and "cues_source" not in got and got["kept"] == 1
    assert subs(one_tile(cues=[a]), do="remove", line=0) is None
    for bad in ({"do": "remove", "line": 2}, {"do": "jump"}):
        with pytest.raises(se.EditError):
            subs(m, **bad)
    with pytest.raises(se.EditError):
        subs(one_tile(), do="clear")


@pytest.mark.parametrize("text, op", [
    ("subtitle 0 add 1.5 Make it so", {"do": "add", "start": "1.5", "text": "Make it so"}),
    ("subtitle 0 add 1.5,3 Make it\\nso", {"do": "add", "start": "1.5", "end": "3", "text": "Make it\nso"}),
    ("subtitle 0 set 2 text=A = B", {"do": "set", "line": 2, "text": "A = B"}),
    ("subtitle 0 set 2 at=3", {"do": "set", "line": 2, "at": "3"}),
    ("subtitle 0 set 2 end=3.5", {"do": "set", "line": 2, "end": "3.5"}),
    ("subtitle 0 remove 2", {"do": "remove", "line": 2}),
    ("subtitle 0 clear", {"do": "clear"}),
])
def test_the_cli_spells_subtitle_operations(text, op):
    assert se.parse_op(text) == {"op": "subtitle", "tile": 0, **op}


@pytest.mark.parametrize("text", ["subtitle 0", "subtitle 0 add 1.5", "subtitle 0 set 1", "subtitle 0 set 1 color=red",
                                  "subtitle 0 remove 1 2", "subtitle 0 clear 1", "subtitle 0 set 1 text"])
def test_bad_subtitle_spellings_are_refused(text):
    with pytest.raises(se.EditError):
        se.parse_op(text)


SID = "0f1e2d3c4b5a6978"


def acting(**action) -> dict:
    """A set of three tiles whose first is an action tile (and plays no clip)."""
    m = board([3])
    m["sets"][0]["tiles"][0].update(file="", action=action)
    return m


def act(m: dict, **op) -> dict:
    """Tile 0's action after one operation on it."""
    return se.apply(m, {"tile": 0, **op})["sets"][0]["tiles"][0].get("action")


def test_an_action_is_changed_field_by_field_and_keeps_the_rest():
    m = acting(kind="stop", fade=1.5, targets=[{"set": 0}], new={"x": 1})
    was = copy.deepcopy(m["sets"][0]["tiles"][0]["action"])
    assert act(m, op="action", do="set", kind="play_on") == {**was, "kind": "play_on"}
    assert act(m, op="action", do="set", fade="2.0004") == {**was, "fade": 2.0}
    assert act(m, op="action", do="set", fade=90)["fade"] == 60    # LeadStinger's most
    assert act(m, op="action", do="remove") is None
    assert m["sets"][0]["tiles"][0]["action"] == was, "apply never changes its input"
    for bad in ({"do": "set"}, {"do": "set", "kind": "explode"}, {"do": "set", "fade": "slow"},
                {"do": "jump"}):
        with pytest.raises(se.EditError):
            act(m, op="action", **bad)


def test_only_a_pad_without_a_clip_takes_an_action():
    m = board([2])
    with pytest.raises(se.EditError):  # LeadStinger refuses one on a tile that plays audio
        act(m, op="action", do="set", kind="stop")
    with pytest.raises(se.EditError):
        act(m, op="action", do="remove")
    with pytest.raises(se.EditError):
        act(m, op="target", do="add", to={})
    m["sets"][0]["tiles"][0]["file"] = ""
    assert act(m, op="action", do="set", kind="stop") == {"kind": "stop", "fade": 3, "targets": []}
    odd = acting()
    odd["sets"][0]["tiles"][0]["action"] = "from the future"
    for op in ({"op": "action", "do": "set", "kind": "stop"}, {"op": "action", "do": "remove"},
               {"op": "target", "do": "add", "to": {}}):
        with pytest.raises(se.EditError):
            act(odd, **op)


def test_a_new_action_pad_is_written_as_leadstinger_writes_one():
    got = se.apply(board([2]), {"op": "add", "action": "stop", "title": " All stop "})
    assert got["sets"][0]["rows"] == [3]
    assert got["sets"][0]["tiles"][2] == {"file": "", "title": "All stop", "color": "indigo",
                                          "action": {"kind": "stop", "fade": 3, "targets": []}}
    with pytest.raises(se.EditError):
        se.apply(board([2]), {"op": "add", "action": "explode"})


def test_targets_are_added_timed_moved_and_removed():
    first, link = {"set": 0, "tile": 1, "offset": 0.5, "new": 1}, {"set": 1, "hosted_set": SID}
    m = acting(kind="play", targets=[first, link], new=1)

    def targets(**op) -> list:
        action = act(m, op="target", **op)
        assert (action["kind"], action["new"]) == ("play", 1)
        return action["targets"]
    assert targets(do="add", to={"tile": 2}) == [first, link, {"set": 0, "tile": 2}]
    assert targets(do="add", to={}, offset="1.5")[2] == {"set": 0, "offset": 1.5}
    assert targets(do="add", to={"hosted_set": SID})[2] == link
    assert targets(do="add", to={"hosted_set": SID, "hosted_tile": "ab"}, offset=0)[2] == {
        **link, "hosted_tile": "ab"}
    assert targets(do="set", target=1, offset=2) == [first, {**link, "offset": 2}]
    assert targets(do="set", target=0, offset=0)[0] == {"set": 0, "tile": 1, "new": 1}
    assert targets(do="set", target=0, offset=9999)[0]["offset"] == 3600
    assert targets(do="move", target=0, at=1) == [link, first]
    assert targets(do="remove", target=0) == [link]
    for bad in ({"do": "add"}, {"do": "add", "to": {"tile": 3}}, {"do": "add", "to": {"hosted_set": "x"}},
                {"do": "add", "to": {"hosted_set": SID, "tile": 1}},   # by place: it may move
                {"do": "add", "to": {"hosted_set": SID, "hosted_tile": ""}},
                {"do": "set", "target": 0}, {"do": "set", "target": 2, "offset": 1},
                {"do": "move", "target": 0, "at": 2}, {"do": "move", "target": 0},
                {"do": "remove", "target": -1}, {"do": "jump", "target": 0}):
        with pytest.raises(se.EditError):
            targets(**bad)
    # The last one off leaves the action, with none; a list that can't be read is left alone.
    assert act(acting(kind="stop", targets=[first]), op="target", do="remove", target=0) == {
        "kind": "stop", "targets": []}
    with pytest.raises(se.EditError):
        act(acting(kind="stop", targets=[first, 7]), op="target", do="remove", target=0)


@pytest.mark.parametrize("text, op", [
    ("action 0 kind=play_on", {"op": "action", "do": "set", "kind": "play_on"}),
    ("action 0 fade=2.5", {"op": "action", "do": "set", "fade": "2.5"}),
    ("action 0 off", {"op": "action", "do": "remove"}),
    ("target 0 add 3", {"op": "target", "do": "add", "to": {"tile": 3}}),
    ("target 0 add all 1.5", {"op": "target", "do": "add", "to": {}, "offset": "1.5"}),
    (f"target 0 add {SID}", {"op": "target", "do": "add", "to": {"hosted_set": SID}}),
    (f"target 0 add {SID}:2", {"op": "target", "do": "add", "to": {"hosted_set": SID, "tile": 2}}),
    ("target 0 add 1234567890123456", {"op": "target", "do": "add",
                                       "to": {"hosted_set": "1234567890123456"}}),
    ("target 0 set 1 offset=2", {"op": "target", "do": "set", "target": 1, "offset": "2"}),
    ("target 0 move 1 0", {"op": "target", "do": "move", "target": 1, "at": 0}),
    ("target 0 remove 1", {"op": "target", "do": "remove", "target": 1}),
])
def test_the_cli_spells_action_operations(text, op):
    assert se.parse_op(text) == {"tile": 0, **op}


def test_the_cli_spells_a_new_action_pad():
    assert se.parse_op("add action stop All stop") == {"op": "add", "action": "stop",
                                                       "title": "All stop"}


@pytest.mark.parametrize("text", ["action 0", "action 0 stop", "action 0 kind", "target 0 add",
                                  "target 0 add x", f"target 0 add {SID}:", f"target 0 add {SID}:x",
                                  "target 0 set 1 2", "target 0 move 1", "target 0 remove 1 2"])
def test_bad_action_spellings_are_refused(text):
    with pytest.raises(se.EditError):
        se.parse_op(text)
