"""Editing a hosted LeadStinger set's manifest as LeadStinger arranges its board (M28).

The web app's set editor (``web/frontend/setgrid.js``) and ``quipclipper sets.edit`` make
the same changes through the same operations; this is the Python copy, and
``web/backend/tests/test_setgrid_js.py`` runs both on the same manifests and compares them.

A set keeps its tiles in one list in reading order; its ``rows`` (pads per grid row) and
``blanks`` (``[row, slot]`` of each blank slot) give the grid's shape, and ``columns`` the
row size new tiles fill. That is LeadStinger's ``src/rows.rs`` (D-111, D-113, D-140 there),
ported rule for rule: :func:`derive`, :func:`put`, :func:`take` and :func:`arrange`.

Every operation returns a new manifest. It changes only the fields it is about and hands
every other one back as it came, unknown ones included (the server's rule, D-155), with
two exceptions. An action tile's ``targets`` name tiles by their place in the set, so a
change of order renumbers them (and drops a target whose tile was removed); a target in
another hosted set names it by id (``hosted_set``, ``hosted_tile``) and stays as it is. And
a trim start moved into a ``vamp`` cuts it there (:func:`_trim_vamp`).
"""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any

# LeadStinger's tile colours (its TileColor, in the order it hands them to new tiles; gray
# is never handed out).
COLORS = ("red", "orange", "yellow", "lime", "green", "mint", "teal", "cyan", "blue",
          "indigo", "purple", "pink", "rose", "crimson", "brown", "gray")
DEFAULT_COLUMNS = 5   # LeadStinger's SoundSet default
MAX_SLOT = 256        # past it, a slot place is the row's end (rows.rs)
GAIN_DB_MAX = 24.0
FADE_MAX = 10.0
EMOJI_MAX_CHARS = 24
VAMP_MIN = 0.05       # seconds: LeadStinger drops a shorter vamp when it reads the set
# What an action pad does to its targets (LeadStinger's ActionKind; play is a group).
ACTION_KINDS = ("play", "fade", "stop", "pause", "play_on")
ACTION_FADE = 3.0     # seconds a new action fades over, LeadStinger's default
ACTION_FADE_MAX = 60.0
OFFSET_MAX = 3600.0   # seconds after the trigger that a group plays a target
# The pictures LeadStinger opens, and how it draws one: under or over the waveform, filling
# the pad or whole inside it, and how solid. Each with its default first.
PICTURE_EXTS = ("png", "jpg", "jpeg", "gif", "webp", "bmp")
PICTURE_LAYERS = ("underlay", "overlay")
PICTURE_FITS = ("fill", "fit")
PICTURE_OPACITY = 0.35
# A tile's subtitles (its ``cues``), LeadStinger's limits: it cuts or drops what is past them.
LINES_MAX = 2000
LINE_CHARS = 500
LINE_WORDS = 200
WORD_CHARS = 64
WORD_MIN = 0.02       # seconds

# The tile fields the editor changes, and what each takes. Each is written the way
# LeadStinger writes it: a field at its default is left out.
FIELDS = ("title", "emoji", "color", "trim_start", "trim_end", "volume", "muted", "gain_db",
          "fade_in", "fade_out", "loop", "hold", "pausable", "one_shot", "vamp",
          "picture", "picture_layer", "picture_fit", "picture_opacity")


class EditError(ValueError):
    """An operation that can't apply to this manifest."""


# --- the slot grid (rows.rs) --------------------------------------------------------------
# A grid is a list of rows, each a list of slots: an int (a tile's index) or None (blank).

def derive(rows: list, blanks: list, n: int, columns: int) -> list[list]:
    """The grid that ``rows`` and ``blanks`` give ``n`` tiles; tiles beyond the rows fill
    the last row up to ``columns``, then rows of ``columns``. A row whose pads ran out goes."""
    cols = max(int(columns), 1)
    out: list[list] = []
    nxt = 0
    for r, k in enumerate(rows):
        k = min(int(k), n - nxt)
        if k <= 0:
            continue
        here = sorted({int(b[1]) for b in blanks if int(b[0]) == r})
        row: list = []
        pads = b = 0
        while pads < k:
            if b < len(here) and here[b] == len(row):
                row.append(None)
                b += 1
            else:
                row.append(nxt)
                nxt += 1
                pads += 1
        row.extend([None] * (len(here) - b))
        out.append(row)
    put(out, {"kind": "append"}, list(range(nxt, n)), cols)
    return out


def put(grid: list[list], place: dict, items: list, columns: int) -> None:
    """Put ``items`` (indices, or None for blanks) at ``place``: ``{"kind": "append"}``,
    ``{"kind": "gap", "row", "at"}`` (before slot ``at``; the row's end past it),
    ``{"kind": "slot", "row", "at"}`` (a blank is filled; past the row's end, blanks fill
    the space up to it), or ``{"kind": "row", "row"}`` (a new row before that row)."""
    if not items:
        return
    cols = max(int(columns), 1)
    kind = place["kind"]
    if kind == "append":
        items = list(items)
        if grid:
            last = grid[-1]
            while len(last) < cols and items:
                last.append(items.pop(0))
        while items:
            grid.append(items[:cols])
            items = items[cols:]
        return
    if kind == "gap":
        row, at = place["row"], place["at"]
        if row < len(grid):
            at = min(at, len(grid[row]))
            grid[row][at:at] = items
        else:
            grid.append(list(items))
        return
    if kind == "slot":
        row, at = place["row"], place["at"]
        if row < len(grid) and at < len(grid[row]) and grid[row][at] is None:
            grid[row][at] = items[0]
            grid[row][at + 1:at + 1] = items[1:]
            return
        if row < len(grid) and len(grid[row]) < at < MAX_SLOT:
            grid[row].extend([None] * (at - len(grid[row])))
            grid[row].extend(items)
            return
        put(grid, {"kind": "gap", "row": row, "at": at}, items, cols)
        return
    if kind == "row":
        grid.insert(min(place["row"], len(grid)), list(items))
        return
    raise EditError(f"unknown place {kind!r}")


def find(grid: list[list], item: int) -> tuple[int, int] | None:
    for r, row in enumerate(grid):
        for s, slot in enumerate(row):
            if slot == item:
                return r, s
    return None


def take(grid: list[list], item: int) -> tuple[int, int] | None:
    """Take ``item``'s slot out of its row (its row stays until :func:`arrange`)."""
    at = find(grid, item)
    if at is not None:
        del grid[at[0]][at[1]]
    return at


def grid_of(the_set: dict) -> list[list]:
    tiles = the_set.get("tiles") or []
    return derive(the_set.get("rows") or [], the_set.get("blanks") or [], len(tiles),
                  _columns(the_set))


def _columns(the_set: dict) -> int:
    c = the_set.get("columns")
    return min(max(int(c), 1), 12) if isinstance(c, (int, float)) else DEFAULT_COLUMNS


def arrange(the_set: dict, grid: list[list], keep: set[int] | None = None) -> None:
    """Lay ``the_set``'s tiles out as ``grid`` says (rows.rs ``arrange``): rows without a
    pad go, the tiles take the grid's reading order and ``rows``/``blanks`` its shape.
    Tiles the grid doesn't name follow at the end, unless ``keep`` leaves them out."""
    tiles = the_set.get("tiles") or []
    grid[:] = [row for row in grid if any(s is not None for s in row)]
    order: list[int] = []
    named: set[int] = set()
    rows: list[int] = []
    blanks: list[list[int]] = []
    for r, row in enumerate(grid):
        pads = 0
        for s, slot in enumerate(row):
            if slot is not None and slot not in named and 0 <= slot < len(tiles):
                order.append(slot)
                named.add(slot)
                pads += 1
            else:
                blanks.append([r, s])
        rows.append(pads)
    order += [i for i in range(len(tiles)) if i not in named and (keep is None or i in keep)]
    new_of = {old: new for new, old in enumerate(order)}
    the_set["tiles"] = [tiles[i] for i in order]
    _renumber_targets(the_set["tiles"], new_of)
    the_set["rows"] = rows
    if blanks:
        the_set["blanks"] = blanks
    else:
        the_set.pop("blanks", None)


def _renumber_targets(tiles: list, new_of: dict[int, int]) -> None:
    """An action tile's targets in this set (``set`` 0) name tiles by place: follow them."""
    for tile in tiles:
        action = tile.get("action") if isinstance(tile, dict) else None
        targets = action.get("targets") if isinstance(action, dict) else None
        if not isinstance(targets, list):
            continue
        kept = []
        for t in targets:
            if isinstance(t, dict) and t.get("set", 0) == 0 and isinstance(t.get("tile"), int):
                if t["tile"] not in new_of:
                    continue
                t = {**t, "tile": new_of[t["tile"]]}
            kept.append(t)
        action["targets"] = kept


# --- the operations -------------------------------------------------------------------------

def _set_of(manifest: dict) -> dict:
    sets = manifest.get("sets")
    if not isinstance(sets, list) or len(sets) != 1 or not isinstance(sets[0], dict):
        raise EditError("a hosted set's manifest holds exactly one set")
    sets[0].setdefault("tiles", [])
    return sets[0]


def _tile(the_set: dict, i) -> int:
    if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(the_set["tiles"]):
        raise EditError(f"there is no tile {i!r} (the set has {len(the_set['tiles'])})")
    return i


def _num(value, lo: float, hi: float, name: str) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise EditError(f"{name} must be a number, not {value!r}") from None
    if not math.isfinite(v):
        raise EditError(f"{name} must be a number, not {value!r}")
    v = math.floor(min(max(v, lo), hi) * 1000 + 0.5) / 1000  # halves up, as setgrid.js
    return v + 0.0  # never -0.0


def _bool(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "on", "yes", "1"):
        return True
    if isinstance(value, str) and value.lower() in ("false", "off", "no", "0", ""):
        return False
    raise EditError(f"{name} must be on or off, not {value!r}")


def press_of(tile: dict) -> dict:
    """The pad options (LeadStinger's D-145): ``hold``, ``pausable`` and ``one_shot``
    override the old single ``mode``; without them, the mode says which is on."""
    if any(tile.get(k) is not None for k in ("hold", "pausable", "one_shot")):
        return {k: bool(tile.get(k)) for k in ("hold", "pausable", "one_shot")}
    mode = tile.get("mode")
    return {"hold": mode == "hold", "pausable": mode == "pause", "one_shot": mode == "restart"}


def _set_press(tile: dict, press: dict) -> None:
    for k in ("hold", "pausable", "one_shot"):
        if press[k]:
            tile[k] = True
        else:
            tile.pop(k, None)
    # The nearest old mode, for older LeadStinger builds (PressOptions::mode).
    tile["mode"] = ("hold" if press["hold"] else "pause" if press["pausable"]
                    else "restart" if press["one_shot"] else "toggle")


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _set_vamp(tile: dict, value: Any) -> None:
    """The section that loops until it is let go: ``[start, end]`` seconds into the clip (or
    ``"start,end"``), inside the trim and :data:`VAMP_MIN` long, as LeadStinger takes it.
    None, empty or ``off``: no vamp."""
    if value in (None, "", "off"):
        tile.pop("vamp", None)
        return
    pair = value.split(",") if isinstance(value, str) else value
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        raise EditError(f"vamp must be START,END in seconds (or off), not {value!r}")
    a, b = (_num(v, 0, 1e7, "vamp") for v in pair)
    # A trim may be finer than the millisecond these are rounded to: not out of it by that.
    start, end = tile.get("trim_start") or 0, tile.get("trim_end")
    if start - 0.001 < a < start:
        a = start
    if end is not None and end < b < end + 0.001:
        b = end
    if b - a < VAMP_MIN or a < start or (end is not None and b > end):
        raise EditError(f"the vamp must lie inside the trim and last at least {VAMP_MIN} s")
    tile["vamp"] = [a, b]


def _trim_vamp(tile: dict) -> None:
    """After the trim's start moved: LeadStinger drops a vamp that begins before it when it
    reads the set, so cut the vamp there, and take it out when too little is left."""
    vamp, start = tile.get("vamp"), tile.get("trim_start") or 0
    if not isinstance(vamp, list) or len(vamp) != 2 or not all(map(_is_num, vamp)):
        return
    if vamp[0] < start:
        if vamp[1] - start >= VAMP_MIN:
            tile["vamp"] = [start, vamp[1]]
        else:
            del tile["vamp"]


def _set_picture(tile: dict, field: str, value: Any) -> None:
    """The picture on the pad, ``media/<sha256>.<ext>``, and how it is drawn. LeadStinger
    writes the three settings with every picture and none without one."""
    if field == "picture":
        if value in (None, "", "off"):
            for k in ("picture", "picture_layer", "picture_fit", "picture_opacity"):
                tile.pop(k, None)
            return
        if _media(value, "picture").rpartition(".")[2] not in PICTURE_EXTS:
            raise EditError(f"a picture is a file of type {', '.join(PICTURE_EXTS)}, not {value!r}")
        tile["picture"] = value
        for k, default in (("picture_layer", PICTURE_LAYERS[0]), ("picture_fit", PICTURE_FITS[0]),
                           ("picture_opacity", PICTURE_OPACITY)):
            if tile.get(k) is None:
                tile[k] = default
        return
    if not tile.get("picture"):
        raise EditError("the tile has no picture")
    if field == "picture_opacity":
        tile[field] = _num(value, 0, 1, field)
        return
    words = PICTURE_LAYERS if field == "picture_layer" else PICTURE_FITS
    if value not in words:
        raise EditError(f"{field} must be {' or '.join(words)}, not {value!r}")
    tile[field] = value


def set_field(tile: dict, field: str, value: Any) -> None:
    """Change one of :data:`FIELDS` on ``tile``, written as LeadStinger writes it."""
    if field == "title":
        tile["title"] = str(value if value is not None else "").replace("\n", " ")[:200]
    elif field == "emoji":
        text = "".join(str(value or "").split())[:EMOJI_MAX_CHARS]
        if text:
            tile["emoji"] = text
        else:
            tile.pop("emoji", None)
    elif field == "color":
        if value not in COLORS:
            raise EditError(f"color must be one of {', '.join(COLORS)}, not {value!r}")
        tile["color"] = value
    elif field == "trim_start":
        v = _num(value, 0, 1e7, field)
        if v:
            tile["trim_start"] = v
        else:
            tile.pop("trim_start", None)
    elif field == "trim_end":
        if value in (None, "", "end"):
            tile.pop("trim_end", None)
        else:
            tile["trim_end"] = _num(value, 0, 1e7, field)
    elif field == "volume":
        tile["volume"] = _num(value, 0, 1, field)
    elif field == "gain_db":
        v = _num(value, -GAIN_DB_MAX, GAIN_DB_MAX, field)
        if v:
            tile["gain_db"] = v
        else:
            tile.pop("gain_db", None)
    elif field in ("fade_in", "fade_out"):
        v = _num(value, 0, FADE_MAX, field)
        if v:
            tile[field] = v
        else:
            tile.pop(field, None)
    elif field in ("loop", "muted"):
        if _bool(value, field):
            tile[field] = True
        else:
            tile.pop(field, None)
    elif field in ("hold", "pausable", "one_shot"):
        press = press_of(tile)
        press[field] = _bool(value, field)
        _set_press(tile, press)
    elif field == "vamp":
        _set_vamp(tile, value)
    elif field in ("picture", "picture_layer", "picture_fit", "picture_opacity"):
        _set_picture(tile, field, value)
    else:
        raise EditError(f"the editor doesn't change {field!r}; one of: {', '.join(FIELDS)}")
    if field in ("trim_start", "trim_end"):
        start, end = tile.get("trim_start", 0), tile.get("trim_end")
        if end is not None and end <= start:
            raise EditError("trim_end must be after trim_start")
    if field == "trim_start":
        _trim_vamp(tile)


def _listed(tile: dict, key: str, what: str) -> list[dict]:
    """A copy of the tile's list of objects ``key``; an edit of one that isn't is refused."""
    items = tile.get(key)
    if items is None:
        return []
    if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
        raise EditError(f"the tile's {key} can't be read, so its {what}s can't be edited here")
    return list(items)


def _nth(items: list, n, what: str) -> int:
    if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n < len(items):
        raise EditError(f"there is no {what} {n!r} (the tile has {len(items)})")
    return n


_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _marker_name(value: Any, others: list[dict]) -> str:
    """A marker's name: some text no other marker of the tile has (LeadStinger finds a
    marker by its name, whatever its case)."""
    name = str(value).replace("\n", " ").strip()[:200].strip()
    if not name:
        raise EditError("a marker's name can't be empty")
    if any(str(m.get("name", "")).translate(_LOWER) == name.translate(_LOWER) for m in others):
        raise EditError(f"the tile has a marker {name!r} already")
    return name


def _marker(tile: dict, op: dict) -> None:
    """Add, change or remove one of the tile's markers, kept in time order."""
    markers = _listed(tile, "markers", "marker")
    do = op.get("do")
    if do == "add":
        name, n = op.get("name"), len(markers) + 1
        if name in (None, ""):
            taken = {str(m.get("name", "")).translate(_LOWER) for m in markers}
            while f"marker {n}" in taken:
                n += 1
            name = f"Marker {n}"
        markers.append({"name": _marker_name(name, markers), "at": _num(op.get("at"), 0, 1e7, "at")})
    elif do in ("set", "remove"):
        n = _nth(markers, op.get("marker"), "marker")
        was = markers.pop(n)
        if do == "set":
            if op.get("name") is None and op.get("at") is None:
                raise EditError("a marker is changed by its at or its name")
            now = dict(was)
            if op.get("name") is not None:
                now["name"] = _marker_name(op["name"], markers)
            if op.get("at") is not None:
                now["at"] = _num(op["at"], 0, 1e7, "at")
            markers.insert(n, now)
    else:
        raise EditError(f"a marker is added, set or removed, not {do!r}")
    markers.sort(key=lambda m: m["at"] if _is_num(m.get("at")) else math.inf)
    if markers:
        tile["markers"] = markers
    else:
        tile.pop("markers", None)


# LeadStinger's white space and control characters, spelled out: Python's and JavaScript's
# own classes differ.
_SPACES = re.compile("[ \t\v\f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+")
_CONTROLS = re.compile("[\x00-\x1f\x7f-\x9f]")


def _line_text(value: Any) -> str:
    """A subtitle line's text as LeadStinger keeps it: its rows, each word apart by one
    space, no control characters."""
    if not isinstance(value, str):
        raise EditError(f"a subtitle line's text must be text, not {value!r}")
    rows = []
    for row in re.split("\r\n|\r|\n", value):
        words = [_CONTROLS.sub("", w)[:WORD_CHARS] for w in _SPACES.split(row)]
        rows.append(" ".join(w for w in words if w))
    text = "\n".join(r for r in rows if r)
    if not text:
        raise EditError("a subtitle line needs some text")
    if len(text) > LINE_CHARS or len(_words_in(text)) > LINE_WORDS:
        raise EditError(f"a subtitle line has at most {LINE_CHARS} characters and {LINE_WORDS} words")
    return text


def _words_in(text: str) -> list[str]:
    return re.split("[ \n]", text)


def _timed_words(line: dict) -> list[dict]:
    """A copy of the line's word timings; none when it has none that can be read."""
    words = line.get("words")
    if not isinstance(words, list) or not all(
            isinstance(w, dict) and _is_num(w.get("start")) and _is_num(w.get("end")) for w in words):
        return []
    return [dict(w) for w in words]


def _keep_source(line: dict) -> None:
    """Before a line's first change, keep its timing as its source gave it: LeadStinger's
    Reset goes back to it, and a new copy from the source finds the line by it."""
    if line.get("source_timing") is None and _is_num(line.get("start")) and _is_num(line.get("end")):
        words = _timed_words(line)
        line["source_timing"] = {"start": line["start"], "end": line["end"],
                                 **({"words": words} if words else {})}


def _retime(line: dict, op: dict) -> None:
    """Move the line whole to ``at``, or its ``start`` or ``end``. Its first and last words
    keep to the line's ends, and words placed here are marked so (``aligned``)."""
    old = line.get("start"), line.get("end")
    words = _timed_words(line)
    if op.get("at") is not None:
        if op.get("start") is not None or op.get("end") is not None:
            raise EditError("a subtitle line is moved by its at, or by its start and end")
        if not all(map(_is_num, old)):
            raise EditError("the line's times can't be read: give it a start and an end")
        start = _num(op["at"], 0, 1e7, "at")
        by = start - old[0]
        end = _num(old[1] + by, 0, 1e7, "at")
        for w in words:
            w["start"], w["end"] = (_num(w[k] + by, 0, 1e7, "at") for k in ("start", "end"))
    else:
        start, end = (v if op.get(k) is None else _num(op[k], 0, 1e7, k)
                      for k, v in zip(("start", "end"), old))
        if not _is_num(start) or not _is_num(end):
            raise EditError("the line's times can't be read: give it a start and an end")
        if words and start != old[0]:
            words[0]["start"] = start
        if words and end != old[1]:
            words[-1]["end"] = end
    if (start, end) == old:
        return
    if end - start < WORD_MIN:
        raise EditError("a subtitle line must end after it starts")
    if words and op.get("at") is None and min(
            words[0]["end"] - words[0]["start"], words[-1]["end"] - words[-1]["start"]) < WORD_MIN:
        raise EditError("the line's first or last word would have no time left: move the "
                        "whole line (at), or time its words in LeadStinger")
    _keep_source(line)
    line["start"], line["end"] = start, end
    if words:
        line["words"], line["aligned"] = words, True


def _retext(line: dict, value: Any) -> None:
    """Give the line other text. The same number of words keep their times; otherwise the
    word timings go, and LeadStinger spreads the words over the line until they are timed."""
    text = _line_text(value)
    if text == line.get("text"):
        return
    _keep_source(line)
    typed, words = _words_in(text), _timed_words(line)
    if words and len(words) == len(typed):
        line["words"] = [{**w, "text": t} for w, t in zip(words, typed)]
    else:
        line.pop("words", None)
        line.pop("aligned", None)
    line["text"] = text
    # A machine-made line someone retyped is theirs: a later transcription leaves it alone.
    if line.get("machine") is not None and line["machine"] is not False:
        del line["machine"]
        line["added"] = True


def line_end(lines: list[dict], at: float, words: int) -> float:
    """Where a new line of ``words`` words starting at ``at`` ends: about 0.3 s a word (0.8
    to 6 s), or where the next line with room before it starts (LeadStinger's rule)."""
    nexts = [x["start"] for x in lines if _is_num(x.get("start")) and x["start"] >= at + WORD_MIN * words]
    return _num(min([at + min(max(0.3 * words, 0.8), 6.0), *nexts]), 0, 1e7, "end")


def _subtitle(tile: dict, op: dict) -> None:
    """Add, change or remove one of the tile's subtitle lines, kept in time order."""
    lines, do = _listed(tile, "cues", "subtitle line"), op.get("do")
    if do == "add":
        if len(lines) >= LINES_MAX:
            raise EditError(f"a tile has at most {LINES_MAX} subtitle lines")
        text, start = _line_text(op.get("text")), _num(op.get("start"), 0, 1e7, "start")
        n = len(_words_in(text))
        end = line_end(lines, start, n) if op.get("end") is None else _num(op["end"], 0, 1e7, "end")
        if end - start < WORD_MIN * n - 0.001:
            raise EditError(f"the line needs at least {WORD_MIN * n:.2f} s for its words")
        # ``added`` keeps it when LeadStinger takes a new copy of the subtitles.
        lines.append({"start": start, "end": end, "text": text, "added": True})
    elif do in ("set", "remove"):
        n = _nth(lines, op.get("line"), "subtitle line")
        line = copy.deepcopy(lines.pop(n))
        if do == "set":
            times = any(op.get(k) is not None for k in ("at", "start", "end"))
            if not times and op.get("text") is None:
                raise EditError("a subtitle line is changed by its text, start, end or at")
            if times:
                _retime(line, op)
            if op.get("text") is not None:
                _retext(line, op["text"])
            lines.insert(n, line)
    elif do == "clear":
        if not lines:
            raise EditError("the tile has no subtitles")
        lines = []
    else:
        raise EditError(f"a subtitle line is added, set or removed, not {do!r}")
    lines.sort(key=lambda x: tuple(x[k] if _is_num(x.get(k)) else math.inf for k in ("start", "end")))
    if lines:
        tile["cues"] = lines
    else:
        tile.pop("cues", None)
        tile.pop("cues_source", None)  # as LeadStinger: no lines, no source


def _action_kind(value: Any) -> str:
    if value not in ACTION_KINDS:
        raise EditError(f"an action is one of {', '.join(ACTION_KINDS)}, not {value!r}")
    return value


def _new_action(kind: Any) -> dict:
    return {"kind": _action_kind(kind), "fade": ACTION_FADE, "targets": []}


def _action_of(tile: dict) -> dict | None:
    """The tile's action, or None; one that can't be read is refused."""
    action = tile.get("action")
    if action is not None and not isinstance(action, dict):
        raise EditError("the tile's action can't be read, so it can't be edited here")
    return action


def _action(tile: dict, op: dict) -> None:
    """Change what an action pad does (``kind``, ``fade``), make a pad without a clip one,
    or take its action off. LeadStinger takes no action on a tile that plays audio."""
    action, do = _action_of(tile), op.get("do")
    if do == "remove":
        if action is None:
            raise EditError("the tile has no action")
        del tile["action"]
        return
    if do != "set":
        raise EditError(f"an action is set or removed, not {do!r}")
    kind, fade = op.get("kind"), op.get("fade")
    if kind is None and fade is None:
        raise EditError("an action is changed by its kind or its fade")
    if action is None:
        if tile.get("file"):
            raise EditError("the tile plays a clip: an action goes on a pad without one")
        action = _new_action("fade")
    action = dict(action)
    if kind is not None:
        action["kind"] = _action_kind(kind)
    if fade is not None:
        action["fade"] = _num(fade, 0, ACTION_FADE_MAX, "fade")
    tile["action"] = action


_SET_ID = re.compile(r"[0-9a-f]{16}")


def _target_to(the_set: dict, to: Any) -> dict:
    """The target ``to`` names, as the manifest keeps it: ``{"tile": i}`` in this set, ``{}``
    every tile of it, ``{"hosted_set": id, "hosted_tile": id}`` a tile of another hosted set
    (a link, the web app's ``setlinks.py``), without ``hosted_tile`` every tile of that."""
    if not isinstance(to, dict):
        raise EditError(f"a target is an object naming a tile or a set, not {to!r}")
    sid, tile = to.get("hosted_set"), to.get("tile")
    if sid is None:
        return {"set": 0} if tile is None else {"set": 0, "tile": _tile(the_set, tile)}
    if not isinstance(sid, str) or not _SET_ID.fullmatch(sid):
        raise EditError(f"hosted_set must be a hosted set's id (16 hex characters), not {sid!r}")
    if tile is not None:
        raise EditError("a tile of another set is named by its hosted_id, not its place")
    there = to.get("hosted_tile")
    if there is None:
        return {"set": 1, "hosted_set": sid}
    if not isinstance(there, str) or not there:
        raise EditError(f"hosted_tile must be a tile's hosted_id, not {there!r}")
    return {"set": 1, "hosted_set": sid, "hosted_tile": there}


def _set_offset(target: dict, value: Any) -> None:
    offset = _num(value, 0, OFFSET_MAX, "offset")
    if offset:
        target["offset"] = offset
    else:
        target.pop("offset", None)


def _target(the_set: dict, tile: dict, op: dict) -> None:
    """Add, change, move or remove one of the targets of the tile's action."""
    action = _action_of(tile)
    if action is None:
        raise EditError("the tile has no action to give targets")
    targets, do = _listed(action, "targets", "target"), op.get("do")
    if do == "add":
        target = _target_to(the_set, op.get("to"))
        if op.get("offset") is not None:
            _set_offset(target, op["offset"])
        targets.append(target)
    elif do in ("set", "move", "remove"):
        n = _nth(targets, op.get("target"), "target")
        target = dict(targets.pop(n))
        if do == "set":
            if op.get("offset") is None:
                raise EditError("a target is changed by its offset")
            _set_offset(target, op["offset"])
            targets.insert(n, target)
        elif do == "move":
            at = _index(op.get("at"), "at")
            if at > len(targets):
                raise EditError(f"there is no place {at} (the tile has {len(targets) + 1} targets)")
            targets.insert(at, target)
    else:
        raise EditError(f"a target is added, set, moved or removed, not {do!r}")
    tile["action"] = {**action, "targets": targets}


def apply(manifest: dict, op: dict) -> dict:
    """``manifest`` with one operation applied (a new copy; the input is left as it is).

    Operations (the web editor's actions):
      {"op": "move", "tile": i, "to": place}   place as for :func:`put`, given for the grid
                                               with the tile taken out (rows keep numbers)
      {"op": "blank", "row": r, "at": s}       a blank slot into the gap before slot s
      {"op": "unblank", "row": r, "at": s}     take the blank slot out
      {"op": "remove", "tile": i}
      {"op": "set", "tile": i, "field": f, "value": v}   f one of FIELDS
      {"op": "marker", "tile": i, "do": "add", "at": seconds, "name": n}   (name optional)
      {"op": "marker", "tile": i, "do": "set", "marker": k, "at": seconds, "name": n}  (either)
      {"op": "marker", "tile": i, "do": "remove", "marker": k}
      {"op": "subtitle", "tile": i, "do": "add", "start": seconds, "end": seconds, "text": t}
                                               (without an end, as long as it takes to say)
      {"op": "subtitle", "tile": i, "do": "set", "line": k, "text": t, "start": seconds,
       "end": seconds}                         (any of them), or "at": seconds (move it whole)
      {"op": "subtitle", "tile": i, "do": "remove", "line": k}
      {"op": "subtitle", "tile": i, "do": "clear"}       every line
      {"op": "action", "tile": i, "do": "set", "kind": k, "fade": seconds}   (either; k one of
                                               ACTION_KINDS; a tile without a clip only)
      {"op": "action", "tile": i, "do": "remove"}
      {"op": "target", "tile": i, "do": "add", "to": t, "offset": seconds}   t as for
                                               :func:`_target_to`; offset (a group's) optional
      {"op": "target", "tile": i, "do": "set", "target": k, "offset": seconds}
      {"op": "target", "tile": i, "do": "move", "target": k, "at": place}
      {"op": "target", "tile": i, "do": "remove", "target": k}
      {"op": "add", "file": "media/…", "title": t}       a new tile at the end
      {"op": "add", "action": k, "title": t}             a new action tile at the end
      {"op": "file", "tile": i, "file": "media/…"}       a tile's new clip
      {"op": "name", "value": name}
    """
    m = copy.deepcopy(manifest)
    s = _set_of(m)
    kind = op.get("op")
    if kind == "move":
        i = _tile(s, op.get("tile"))
        grid = grid_of(s)
        take(grid, i)
        put(grid, _place(op.get("to")), [i], _columns(s))
        arrange(s, grid)
    elif kind == "blank":
        grid = grid_of(s)
        r, at = _slot(op)
        if r >= len(grid):
            raise EditError(f"there is no row {r} (a row can't be all blanks)")
        put(grid, {"kind": "gap", "row": r, "at": at}, [None], 1)
        arrange(s, grid)
    elif kind == "unblank":
        grid = grid_of(s)
        r, at = _slot(op)
        if r >= len(grid) or at >= len(grid[r]) or grid[r][at] is not None:
            raise EditError(f"slot {at} of row {r} isn't blank")
        del grid[r][at]
        arrange(s, grid)
    elif kind == "remove":
        i = _tile(s, op.get("tile"))
        grid = grid_of(s)
        take(grid, i)
        arrange(s, grid, keep=set(range(len(s["tiles"]))) - {i})
    elif kind == "set":
        set_field(s["tiles"][_tile(s, op.get("tile"))], op.get("field"), op.get("value"))
    elif kind == "marker":
        _marker(s["tiles"][_tile(s, op.get("tile"))], op)
    elif kind == "subtitle":
        _subtitle(s["tiles"][_tile(s, op.get("tile"))], op)
    elif kind == "action":
        _action(s["tiles"][_tile(s, op.get("tile"))], op)
    elif kind == "target":
        _target(s, s["tiles"][_tile(s, op.get("tile"))], op)
    elif kind == "add":
        n = len(s["tiles"])
        acts = op.get("action") is not None
        tile = ({"file": "", "action": _new_action(op["action"])} if acts
                else {"file": _media(op.get("file"))})
        title = str(op.get("title") or "").strip()
        if title:
            tile["title"] = title[:200]
        # As LeadStinger colours a new one: an action tile indigo, others TileColor::nth.
        tile["color"] = "indigo" if acts else COLORS[n % (len(COLORS) - 1)]
        grid = grid_of(s)
        s["tiles"].append(tile)
        put(grid, {"kind": "append"}, [n], _columns(s))
        arrange(s, grid)
    elif kind == "file":
        s["tiles"][_tile(s, op.get("tile"))]["file"] = _media(op.get("file"))
    elif kind == "name":
        name = str(op.get("value") or "").strip()
        if not 1 <= len(name) <= 80:
            raise EditError("a set's name is 1 to 80 characters")
        s["name"] = name
    else:
        raise EditError(f"unknown operation {kind!r}")
    return m


def _place(to) -> dict:
    if not isinstance(to, dict) or to.get("kind") not in ("gap", "slot", "row"):
        raise EditError("to must be a place: {kind: gap|slot|row, row, at}")
    out = {"kind": to["kind"], "row": _index(to.get("row"), "row")}
    if to["kind"] != "row":
        out["at"] = _index(to.get("at"), "at")
    return out


def _slot(op: dict) -> tuple[int, int]:
    return _index(op.get("row"), "row"), _index(op.get("at"), "at")


def _index(v, name: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < 0:
        raise EditError(f"{name} must be a whole number from 0, not {v!r}")
    return v


def _media(v, name: str = "file") -> str:
    if not isinstance(v, str) or not v.startswith("media/"):
        raise EditError(f"{name} must name media/<sha256>.<ext> (sets.add-media), not {v!r}")
    return v


# --- the CLI's spelling -------------------------------------------------------------------

OP_HELP = """\
move TILE slot ROW:SLOT   into that slot (a blank is filled; past the row's end, blanks
                          fill the space up to it)
move TILE gap ROW:SLOT    into the gap before that slot (the row's end past it)
move TILE row ROW         as a new row before row ROW (the row count: a new last row)
blank ROW:SLOT            a blank slot into the gap before that slot
unblank ROW:SLOT          take that blank slot out
remove TILE
set TILE FIELD=VALUE      FIELD one of title, emoji, color, trim_start, trim_end (empty:
                          the clip's end), volume (0-1), muted, gain_db (+-24), fade_in,
                          fade_out (0-10 s), loop, hold, pausable, one_shot (on/off),
                          vamp (START,END seconds into the clip, or off), picture
                          (media/SHA.EXT, sets.add-media first, or off), picture_layer
                          (underlay or overlay), picture_fit (fill or fit),
                          picture_opacity (0-1)
marker TILE add SECONDS [NAME]    a named point to jump to, in seconds into the clip
marker TILE set N at=SECONDS      move marker N (they are in time order), or name=NAME
marker TILE remove N
subtitle TILE add START[,END] TEXT    a line spoken in the clip, in seconds into it; without
                          END it lasts as long as its words take (\\n in TEXT: a new row)
subtitle TILE set N text=TEXT     retype line N (they are in time order), or start=SECONDS,
                          end=SECONDS, or at=SECONDS (move it whole, its words too)
subtitle TILE remove N
subtitle TILE clear       take every subtitle line off
action TILE kind=KIND     what an action pad does: play (a group), fade, stop, pause or
                          play_on; a pad without a clip becomes one
action TILE fade=SECONDS  how long a fade takes (0-60)
action TILE off           take the action off
target TILE add WHO [OFFSET]      act on WHO: a pad of this set by its number, or all (every
                          pad of this set), SET_ID:PAD or SET_ID (a pad, or every pad, of
                          another hosted set); OFFSET: seconds after the trigger (a group)
target TILE set N offset=SECONDS
target TILE move N PLACE
target TILE remove N
add media/SHA.EXT [TITLE] a new tile at the end (sets.add-media first)
add action KIND [TITLE]   a new action pad at the end
file TILE media/SHA.EXT   the tile's new clip
name NAME                 rename the set
Tiles, rows, slots, markers, subtitle lines and targets count from 0; places are for the grid with the moved tile taken out.
A JSON object ({"op": "move", ...}) is taken as it is."""


def _parse_target(text: str, who: str) -> dict:
    """WHO a target names (:data:`OP_HELP`). A pad of another set comes back by its place,
    ``{"hosted_set": id, "tile": i}``: sets.edit asks the server for its id."""
    if who == "all":
        return {}
    sid, _, pad = who.lower().partition(":")
    if _SET_ID.fullmatch(sid) and (pad.isdecimal() or ":" not in who):
        return {"hosted_set": sid, **({"tile": int(pad)} if pad else {})}
    if who.isdecimal():
        return {"tile": int(who)}
    raise EditError(f"{text!r}: a target is a pad's number, all, SET_ID or SET_ID:PAD, "
                    f"not {who!r}")


def parse_op(text: str) -> dict:
    """One operation as the CLI spells it (:data:`OP_HELP`), or a JSON object."""
    text = text.strip()
    if text.startswith("{"):
        try:
            op = json.loads(text)
        except ValueError as exc:
            raise EditError(f"bad JSON operation: {exc}") from None
        if not isinstance(op, dict):
            raise EditError("a JSON operation is an object")
        return op
    words = text.split(None, 1)
    if not words:
        raise EditError("an empty operation")
    verb, rest = words[0].lower(), (words[1] if len(words) > 1 else "")

    def num(w: str) -> int:
        try:
            return int(w)
        except ValueError:
            raise EditError(f"{text!r}: {w!r} isn't a whole number") from None

    def rs(w: str) -> tuple[int, int]:
        parts = w.split(":")
        if len(parts) != 2:
            raise EditError(f"{text!r}: write a slot as ROW:SLOT, not {w!r}")
        return num(parts[0]), num(parts[1])

    args = rest.split()
    if verb == "move" and len(args) == 3 and args[1] in ("slot", "gap"):
        r, s = rs(args[2])
        return {"op": "move", "tile": num(args[0]), "to": {"kind": args[1], "row": r, "at": s}}
    if verb == "move" and len(args) == 3 and args[1] == "row":
        return {"op": "move", "tile": num(args[0]), "to": {"kind": "row", "row": num(args[2])}}
    if verb in ("blank", "unblank") and len(args) == 1:
        r, s = rs(args[0])
        return {"op": verb, "row": r, "at": s}
    if verb == "remove" and len(args) == 1:
        return {"op": "remove", "tile": num(args[0])}
    if verb == "set":
        parts = rest.split(None, 1)
        if len(parts) == 2 and "=" in parts[1]:
            field, value = parts[1].split("=", 1)
            return {"op": "set", "tile": num(parts[0]), "field": field.strip(), "value": value}
    if verb == "marker" and len(args) >= 3:
        op = {"op": "marker", "tile": num(args[0]), "do": args[1]}
        last = rest.split(None, 3)[3:]
        if args[1] == "add":
            return {**op, "at": args[2], "name": last[0].strip() if last else ""}
        if args[1] == "remove" and not last:
            return {**op, "marker": num(args[2])}
        if args[1] == "set" and last and last[0].split("=", 1)[0] in ("at", "name") and "=" in last[0]:
            key, value = last[0].split("=", 1)
            return {**op, "marker": num(args[2]), key: value}
    if verb == "subtitle" and args[1:] == ["clear"]:
        return {"op": "subtitle", "tile": num(args[0]), "do": "clear"}
    if verb == "subtitle" and len(args) >= 3:
        op = {"op": "subtitle", "tile": num(args[0]), "do": args[1]}
        last = rest.split(None, 3)[3:]
        if args[1] == "add" and last:
            start, comma, end = args[2].partition(",")
            return {**op, "start": start, **({"end": end} if comma else {}),
                    "text": last[0].replace("\\n", "\n")}
        if args[1] == "remove" and not last:
            return {**op, "line": num(args[2])}
        if args[1] == "set" and last:
            key, eq, value = last[0].partition("=")
            if eq and key in ("text", "start", "end", "at"):
                return {**op, "line": num(args[2]),
                        key: value.replace("\\n", "\n") if key == "text" else value}
    if verb == "action" and len(args) == 2:
        if args[1] == "off":
            return {"op": "action", "tile": num(args[0]), "do": "remove"}
        key, eq, value = args[1].partition("=")
        if eq and key in ("kind", "fade"):
            return {"op": "action", "tile": num(args[0]), "do": "set", key: value}
    if verb == "target" and 3 <= len(args) <= 4:
        op = {"op": "target", "tile": num(args[0]), "do": args[1]}
        if args[1] == "add":
            return {**op, "to": _parse_target(text, args[2]),
                    **({"offset": args[3]} if len(args) == 4 else {})}
        if args[1] == "set" and len(args) == 4 and args[3].startswith("offset="):
            return {**op, "target": num(args[2]), "offset": args[3].split("=", 1)[1]}
        if args[1] == "move" and len(args) == 4:
            return {**op, "target": num(args[2]), "at": num(args[3])}
        if args[1] == "remove" and len(args) == 3:
            return {**op, "target": num(args[2])}
    if verb == "add" and len(args) >= 2 and args[0] == "action":
        parts = rest.split(None, 2)
        return {"op": "add", "action": parts[1], "title": parts[2] if len(parts) > 2 else ""}
    if verb == "add" and args:
        parts = rest.split(None, 1)
        return {"op": "add", "file": parts[0], "title": parts[1] if len(parts) > 1 else ""}
    if verb == "file" and len(args) == 2:
        return {"op": "file", "tile": num(args[0]), "file": args[1]}
    if verb == "name" and rest.strip():
        return {"op": "name", "value": rest.strip()}
    raise EditError(f"can't read the operation {text!r}:\n{OP_HELP}")
